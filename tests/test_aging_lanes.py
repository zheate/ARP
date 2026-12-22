"""Real spawned workers with in-memory hardware. No scans or instrument APIs."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tauri_bridge.aging_worker import serve
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tests.test_station_runtime import _FakeController


def simulated_worker(pipe, root, number, defaults):
    class Supply(_FakeController):
        def __init__(self, resource, **kwargs):
            super().__init__()
            self.resource = resource
            self.output_enabled = False

        def set_output_enabled(self, enabled):
            if not enabled and (root / f"off{number}").exists():
                raise RuntimeError("模拟下电失败")
            super().set_output_enabled(enabled)

        def connect_device(self, index):
            return True, "OK"

    class Meter:
        def __init__(self, resource):
            self.resource = resource

        def test(self):
            return "OK"

        def set_wavelength(self, value):
            pass

        def read_power_w(self):
            if (root / f"disconnect{number}").exists():
                raise RuntimeError("模拟探头断开")
            return 10.123456789 + number

        def close(self):
            pass

    module = SimpleNamespace(CaihuangPowerMeter=Meter, LaserPointPowerMeter=Meter,
                             normalize_resource=str)
    with (patch.dict(sys.modules, {"tools.power_meter_mvp": module}),
          patch("tauri_bridge.station_runtime.TdkLambdaPowerSupply", Supply),
          patch("tauri_bridge.device_discovery.DeviceDiscoveryService._refresh_spectrometer",
                side_effect=AssertionError("老化不得识别光谱仪"))):
        serve(pipe, root, number, defaults)


class AgingLaneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.b = HeadlessBackend(JsonSettings(self.root / "settings.json"))
        self.addCleanup(self.b.export_worker.graceful_stop)
        self.addCleanup(self.b.aging.close)
        with patch("tauri_bridge.aging.serve", simulated_worker):
            self.b.dispatch("aging.open", {})
        self.wait(lambda: all(self.state(n) for n in range(1, 5)))

    def state(self, n):
        return self.b.dispatch("aging.overview", {})["lanes"][n - 1]["snapshot"]

    def wait(self, condition):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.05)
        for n in range(1, 5):
            s = self.state(n) or {}
            print(n, s.get("automaticTest", {}).get("detail"), s.get("status"), s.get("safety", {}).get("shutdown"))
        self.fail("工位状态超时")

    def command(self, n, action, **args):
        s = self.state(n)
        return self.b.dispatch("aging.command", {"lane": n, "action": action, "args": args,
                               "generation": s["generation"], "runtimeId": s["backend"]["runtimeId"]})

    def setup_channel(self, n):
        self.command(n, "app.configure", sn=f"SN{n}", outputDir=str(self.root),
                     initialCurrentA=1, targetCurrentA=1, powerSupplyKind="tdk",
                     tdkResource=f"ASRL{n}::INSTR", powerMeterResource=f"ASRL{n+10}::INSTR",
                     agingSchedule=dict(durationMs=4500, intervalMs=500, durationUnit="h", intervalUnit="min"))
        result = self.command(n, "powerSupply.connect")
        self.assertFalse(result["devices"]["powerSupply"]["outputEnabled"])
        self.command(n, "powerMeter.start")
        self.wait(lambda: self.state(n)["devices"]["powerMeter"]["quality"] == "live")
        with self.assertRaisesRegex(RuntimeError, "电压"):
            self.command(n, "powerSupply.setOutput", enabled=True)
        self.command(n, "powerSupply.setVoltage", voltageV=12)
        self.command(n, "powerSupply.setOutput", enabled=True)

    def test_independent_hold_stop_failure_export_and_next(self):
        for n in range(1, 5):
            self.setup_channel(n)
        for n in range(1, 5):
            self.command(n, "automatic.start")
        self.wait(lambda: all(self.state(n)["trend"] for n in range(1, 5)))
        self.b.dispatch("aging.stop", {"lane": 2})
        self.assertTrue(self.state(2)["safety"]["shutdown"]["confirmed"])
        self.assertEqual(self.state(1)["automaticTest"]["state"], "waiting_voltage")
        (self.root / "disconnect3").touch()
        self.wait(lambda: all(self.state(n)["automaticTest"]["state"] == "completed" for n in range(1, 5)))
        for n in range(1, 5):
            s = self.state(n)
            self.assertTrue(s["safety"]["shutdown"]["confirmed"])
            self.assertEqual(s["configuration"]["sn"], f"SN{n}")
            self.assertTrue(Path(s["automaticTest"]["exportPath"]).is_file())
            self.assertEqual(s["trend"][0], [0, 10.123456789 + n])
            if n in {1, 4}:
                self.assertEqual(s["automaticTest"]["terminalOutcome"], "succeeded")
                self.assertEqual(len(s["trend"]), 10)
            else:
                self.assertNotEqual(s["automaticTest"]["terminalOutcome"], "succeeded")
        self.assertEqual(self.command(1, "automatic.nextDevice")["configuration"]["sn"], "")
        self.assertEqual(self.state(4)["configuration"]["sn"], "SN4")

    def test_conflicts_stale_request_and_shutdown(self):
        self.setup_channel(1)
        self.command(2, "app.configure", powerSupplyKind="tdk", tdkResource="COM1")
        with self.assertRaisesRegex(ValueError, "占用"):
            self.command(2, "powerSupply.connect")
        self.b.dispatch("app.configure", {"powerMeterResource": "ASRL11::INSTR"})
        with self.assertRaisesRegex(ValueError, "占用"):
            self.b.dispatch("powerMeter.start", {})
        with self.assertRaises(ValueError):
            self.command(2, "spectrometer.start")
        stale = self.state(1)
        result = self.b.dispatch("app.shutdown", {})
        self.assertTrue(result["shutdownConfirmed"], result)
        with self.assertRaisesRegex(ValueError, "状态已更新"):
            self.b.dispatch("aging.command", {"action": "automatic.start", "lane": 1,
                           "generation": stale["generation"], "runtimeId": stale["backend"]["runtimeId"]})

    def test_shutdown_fault_blocks_exit_and_other_lanes_still_stop(self):
        self.setup_channel(1)
        self.setup_channel(2)
        (self.root / "off1").touch()
        result = self.b.dispatch("app.shutdown", {})
        self.assertFalse(result["shutdownConfirmed"])
        self.assertIn("老化工位 1", result["shutdown"]["reason"])
        self.assertTrue(self.state(2)["safety"]["shutdown"]["confirmed"])
        (self.root / "off1").unlink()
        self.assertTrue(self.b.dispatch("app.shutdown", {})["shutdownConfirmed"])

    def test_same_sn_rejected_while_other_station_runs(self):
        self.setup_channel(1)
        self.setup_channel(2)
        self.command(1, "automatic.start")
        self.command(2, "app.configure", sn="sn1")
        with self.assertRaisesRegex(ValueError, "占用"):
            self.command(2, "automatic.start")
        self.b.dispatch("app.stopAll", {})
        self.assertFalse(self.state(2)["devices"]["powerSupply"]["outputEnabled"])
        self.assertTrue(self.state(1)["safety"]["shutdown"]["confirmed"])
