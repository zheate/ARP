"""Real spawned workers with in-memory hardware. No scans or instrument APIs."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tauri_bridge.aging_worker import serve, snapshot
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tests.test_station_runtime import _FakeController
from tests.test_az_power_supply import Instrument


def simulated_worker(pipe, root, number, defaults):
    class Supply(_FakeController):
        def __init__(self, resource, **kwargs):
            super().__init__()
            self.resource = resource
            self.output_enabled = False

        def set_output_enabled(self, enabled):
            if not enabled and (root / f"drop{number}").exists():
                with (root / f"off-setpoints{number}").open("a", encoding="utf-8") as log:
                    print(self.current_a, file=log)
            if not enabled and (root / f"off{number}").exists():
                raise RuntimeError("模拟下电失败")
            super().set_output_enabled(enabled)

        def read_output_voltage(self):
            if (root / f"fail-voltage{number}").exists():
                raise TimeoutError("模拟电源通信中断")
            return super().read_output_voltage()

        def connect_device(self, index):
            return True, "OK"

        def disconnect_device(self):
            if self.output_enabled or self.current_a != 0 or (root / f"close-fail{number}").exists():
                return False
            return super().disconnect_device()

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
            if (root / f"drop{number}").exists():
                return 4.0
            return 10.123456789 + number

        def close(self):
            pass

    module = SimpleNamespace(CaihuangPowerMeter=Meter, LaserPointPowerMeter=Meter,
                             normalize_resource=str)
    with (patch.dict(sys.modules, {"tools.power_meter_mvp": module}),
          patch("tauri_bridge.station_runtime.TdkLambdaPowerSupply", Supply),
          patch("tauri_bridge.device_discovery.list_tdk_serial_resources", return_value=["ASRL10::INSTR"]),
          patch("tauri_bridge.device_discovery.DeviceDiscoveryService._refresh_spectrometer",
                side_effect=AssertionError("老化不得识别光谱仪"))):
        serve(pipe, root, number, defaults)


class AgingSnapshotTests(unittest.TestCase):
    def test_decay_reference_survives_trend_sampling(self):
        backend = MagicMock(aging_voltage_sent=None)
        backend.snapshot.return_value = {}
        backend.runtime.automatic_hold_started_at = None
        for count in (0, 1, 2, 3, 600, 601, 602, 1200, 6001):
            with self.subTest(count=count):
                backend.runtime.aging_power_points = [
                    {"elapsedMinutes": i + 1, "powerW": i + 0.1234567} for i in range(count)
                ]
                trend = snapshot(backend)["trend"]
                self.assertLessEqual(len(trend), 600)
                self.assertEqual(trend[:1], [[60, 0.1234567]] if count else [])
                if count:
                    self.assertEqual(trend[-1], [count * 60, count - 1 + 0.1234567])
                self.assertEqual(len(trend), len({t for t, _ in trend}))


class AgingLaneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.open_workers()

    def open_workers(self):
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

    def setup_channel(self, n, *, duration_ms=4500, interval_ms=500):
        self.command(n, "app.configure", sn=f"SN{n}", outputDir=str(self.root),
                     initialCurrentA=1, targetCurrentA=1, powerSupplyKind="tdk",
                     tdkResource=f"ASRL{n}::INSTR", powerMeterResource=f"ASRL{n+10}::INSTR",
                     agingSchedule=dict(durationMs=duration_ms, intervalMs=interval_ms, durationUnit="h", intervalUnit="min"))
        result = self.command(n, "powerSupply.connect")
        self.assertFalse(result["devices"]["powerSupply"]["outputEnabled"])
        self.command(n, "powerMeter.start")
        self.wait(lambda: self.state(n)["devices"]["powerMeter"]["quality"] == "live")
        with self.assertRaisesRegex(RuntimeError, "电压"):
            self.command(n, "powerSupply.setOutput", enabled=True)
        self.command(n, "powerSupply.setVoltage", voltageV=12)
        self.command(n, "powerSupply.setOutput", enabled=True)

    def test_ramp_settings_are_independent_and_survive_worker_restart(self):
        expected = {}
        for n in range(1, 5):
            params = dict(initialCurrentA=n / 4, currentStepA=n + 0.25,
                          agingSchedule=dict(durationMs=180000, intervalMs=60000, durationUnit="min",
                                             intervalUnit="min", settleMs=n * 10000,
                                             settleUnit=("s", "min", "h", "d")[n - 1]),
                          rampDownStepA=n + 0.75, rampDownIntervalS=1 + n / 10)
            expected[n] = params
            saved = self.command(n, "app.configure", **params)["configuration"]
            self.assertEqual({k: saved[k] for k in params}, params)
        self.b.aging.close()
        old = JsonSettings(self.root / "aging-1" / "settings.json")
        old.update({"runtime/configuration": {**old.get("runtime/configuration", {}), "powerMeterIntervalMs": 50}})
        self.open_workers()
        for n, params in expected.items():
            restored = self.state(n)["configuration"]
            self.assertEqual(restored["powerMeterIntervalMs"], 500)
            self.assertEqual({k: restored[k] for k in params}, params)

    def test_settling_precedes_station_clock_and_first_record(self):
        self.setup_channel(1)
        self.command(1, "app.configure", agingSchedule=dict(durationMs=3000, intervalMs=1000,
                                                           durationUnit="min", intervalUnit="min", settleMs=2000))
        self.command(1, "automatic.start")
        self.wait(lambda: self.state(1).get("settling"))
        waiting = self.state(1)
        self.assertIn("首点稳定中", waiting["automaticTest"]["detail"])
        self.assertIsNone(waiting["automaticTest"]["currentDwellElapsedS"])
        self.assertFalse(waiting["trend"])
        self.wait(lambda: bool(self.state(1)["trend"]))
        running = self.state(1)
        self.assertFalse(running["settling"])
        self.assertEqual(running["trend"][0][0], 1)
        self.wait(lambda: self.state(1)["automaticTest"]["state"] == "completed")
        finished = self.state(1)
        self.assertEqual([p[0] for p in finished["trend"]], [1, 2, 3])
        self.assertTrue(finished["safety"]["shutdown"]["confirmed"])
        self.assertTrue(finished["safety"]["shutdown"]["outputOffConfirmed"])
        self.assertEqual(finished["safety"]["shutdown"]["measuredCurrentA"], 0)
        self.assertFalse(finished["devices"]["powerSupply"]["connected"])
        self.assertIsNone(finished["voltageSent"])
        self.wait(lambda: self.state(1)["automaticTest"]["exportStatus"] == "completed")
        self.command(1, "automatic.nextDevice")
        self.assertTrue(self.command(1, "powerSupply.connect")["devices"]["powerSupply"]["connected"])
        with self.assertRaisesRegex(RuntimeError, "电压"):
            self.command(1, "powerSupply.setOutput", enabled=True)

    def test_disconnect_failure_preserves_off_confirmation_and_connection_for_retry(self):
        self.setup_channel(1)
        marker = self.root / "close-fail1"
        marker.touch()
        self.b.dispatch("aging.stop", {"lane": 1})
        snap = self.state(1)
        self.assertTrue(snap["safety"]["shutdown"]["confirmed"])
        self.assertIn("断开电源连接失败", snap["safety"]["shutdown"]["reason"])
        self.assertTrue(snap["devices"]["powerSupply"]["connected"])
        self.assertFalse(snap["devices"]["powerSupply"]["outputEnabled"])
        marker.unlink()
        self.assertFalse(self.command(1, "powerSupply.disconnect")["devices"]["powerSupply"]["connected"])

    def test_meter_setup_preview_uses_only_this_lanes_live_samples(self):
        self.assertEqual(self.b.configuration["powerMeterIntervalMs"], 50)
        self.assertEqual([self.state(n)["configuration"]["powerMeterIntervalMs"] for n in range(1, 5)], [500] * 4)
        # Older clients and saved configurations can still supply the ordinary test cadence.
        self.command(1, "app.configure", powerMeterResource="ASRL11::INSTR", powerMeterIntervalMs=50)
        self.command(1, "powerMeter.start")
        self.wait(lambda: len(self.state(1)["measurements"].get("power", [])) >= 5)
        snap = self.state(1)
        preview = snap["measurements"]["power"]
        self.assertEqual(snap["configuration"]["powerMeterIntervalMs"], 500)
        self.assertAlmostEqual((preview[-1]["elapsedS"] - preview[0]["elapsedS"]) / (len(preview) - 1),
                               .5, delta=.1)
        self.assertEqual(preview[-1]["powerW"], snap["devices"]["powerMeter"]["powerW"])
        self.assertTrue(all(p["powerW"] == 11.123456789 for p in preview))
        self.assertLess(preview[0]["elapsedS"], preview[-1]["elapsedS"])
        self.assertEqual(snap["trend"], [])
        self.assertNotIn("power", self.state(2)["measurements"])
        self.assertNotIn("power", self.command(1, "powerMeter.stop")["measurements"])

    def test_two_az_lanes_share_port_without_sharing_output(self):
        port = Instrument()
        port.units[2] = {**port.values, 0x50: b"TEST-002".ljust(16)}
        manager = MagicMock()
        manager.open_resource.side_effect = port.open
        with patch("tools.visa_session._default_pool._factory", return_value=manager):
            for n in [1, 2, 3]:
                self.command(n, "app.configure", powerSupplyKind="az", azResource="ASRL10::INSTR",
                             azAddress=min(n, 2), sn=f"AZ-{n}", outputDir=str(self.root),
                             powerMeterResource=f"ASRL{n + 10}::INSTR")
            for n in [1, 2]:
                self.command(n, "device.refresh", device="powerSupply")
                self.wait(lambda: not self.state(n)["devices"]["powerSupply"]["detecting"])
                rows = self.state(n)["devices"]["powerSupply"]["identities"]
                self.assertEqual([row["address"] for row in rows], [1, 2] if n == 1 else [2])
                self.command(n, "powerSupply.connect")
                self.command(n, "powerMeter.start")
                self.wait(lambda: self.state(n)["devices"]["powerMeter"]["quality"] == "live")
                self.command(n, "powerSupply.setVoltage", voltageV=10 + n)
                self.command(n, "powerSupply.setOutput", enabled=True)
            with self.assertRaisesRegex(ValueError, "占用"):
                self.command(3, "powerSupply.connect")
            self.command(3, "app.configure", azAddress=3, azBaudRate=4800)
            with self.assertRaisesRegex(ValueError, "波特率"):
                self.command(3, "powerSupply.connect")
            self.b.dispatch("app.configure", {"powerMeterResource": "ASRL10::INSTR"})
            with self.assertRaisesRegex(ValueError, "占用"):
                self.b.dispatch("powerMeter.start", {})
            self.assertEqual([port.units[i][31] for i in [1, 2]], [11000, 12000])
            self.b.dispatch("aging.stop", {"lane": 1})
            self.assertEqual([port.units[i][33] for i in [1, 2]], [0, 1])
            self.assertFalse(self.state(1)["devices"]["powerSupply"]["connected"])
            self.assertFalse(port.closed)
            self.command(2, "powerSupply.read", value="outputVoltage")
            self.assertEqual(port.sent[-1][:4], bytes([2, 3, 0, 0x30]))
            self.b.dispatch("aging.stop", {"lane": 2})
            self.assertFalse(self.state(2)["devices"]["powerSupply"]["connected"])
            self.assertTrue(port.closed)
            self.assertEqual(port.units[2][33], 0)
            self.assertEqual(manager.open_resource.call_count, 2)  # Initial scan, then one shared connection.
            for i, frame in enumerate(port.sent[1:], 1):
                if frame[0] != port.sent[i - 1][0]:
                    self.assertGreaterEqual(port.times[i] - port.times[i - 1], .100)

    def test_power_drop_protects_only_affected_lanes_between_records(self):
        for n in (1, 2, 3):
            self.setup_channel(n, duration_ms=120000, interval_ms=5000)
            self.command(n, "automatic.start")
        self.wait(lambda: all(self.state(n)["trend"] for n in (1, 2, 3)))
        self.wait(lambda: self.state(3)["automaticTest"]["currentDwellElapsedS"] >= 5.2)
        (self.root / "off2").touch()
        try:
            for n in (1, 2):
                (self.root / f"drop{n}").touch()
            self.wait(lambda: all(self.state(n)["automaticTest"]["state"] == "completed" for n in (1, 2)))
            first, second = self.state(1), self.state(2)
            self.assertEqual(first["automaticTest"]["terminalOutcome"], "aborted_shutdown_confirmed")
            self.assertTrue(first["safety"]["shutdown"]["confirmed"])
            self.assertFalse(first["devices"]["powerSupply"]["outputEnabled"])
            self.assertFalse(first["devices"]["powerSupply"]["connected"])
            self.assertTrue(second["devices"]["powerSupply"]["connected"])
            self.assertEqual(first["trend"], [[5, 11.123456789]])
            self.assertEqual(second["automaticTest"]["terminalOutcome"], "shutdown_unconfirmed")
            self.assertFalse(second["safety"]["shutdown"]["confirmed"])
            # Both workers must issue OFF at the original 1 A setpoint, even on failure.
            for n in (1, 2):
                at_off = (self.root / f"off-setpoints{n}").read_text(encoding="utf-8").splitlines()
                self.assertEqual(float(at_off[0]), 1.0)
            self.assertEqual(self.state(3)["automaticTest"]["state"], "waiting_voltage")
            self.assertTrue(self.state(3)["devices"]["powerSupply"]["outputEnabled"])
            self.wait(lambda: self.state(1)["automaticTest"]["exportStatus"] == "completed")
            self.assertTrue(Path(self.state(1)["automaticTest"]["exportPath"]).is_file())
            # Command replies repeat the worker's notice list.
            self.command(1, "automatic.nextDevice")
            notices = self.b.snapshot({"view": "data"})["backend"]["notices"]
            alerts = [item for item in notices if item.get("code") == "power_protection"]
            self.assertEqual(len(alerts), 2, notices)
            for n in (1, 2):
                message, = [a["message"] for a in alerts if f"老化工位 {n:02d}" in a["message"]]
                self.assertIn(f"{10 + n}.1235 W 降至 4 W", message)
            self.assertFalse(any(a["message"] == first["automaticTest"]["terminalReason"] for a in notices))
            self.assertTrue(any("模拟下电失败" in a["message"] for a in notices))
        finally:
            (self.root / "off2").unlink()
            self.b.dispatch("app.stopAll", {})

    def test_four_workers_without_ui_polling_for_one_minute(self):
        for n in range(1, 5):
            self.setup_channel(n, duration_ms=60000, interval_ms=2000)
        for n in range(1, 5):
            self.command(n, "automatic.start")
        # Simulate a frozen renderer. No overview requests or other commands.
        time.sleep(60)
        self.wait(lambda: all(self.state(n)["automaticTest"]["state"] == "completed" for n in range(1, 5)))
        for n in range(1, 5):
            s = self.state(n)
            self.assertEqual(s["automaticTest"]["terminalOutcome"], "succeeded", s["automaticTest"])
            self.assertTrue(s["safety"]["shutdown"]["confirmed"])
            self.assertEqual(s["collected"], 30)
            self.assertEqual(s["automaticTest"]["savedPointCount"], 30)
            self.assertEqual([round(t, 5) for t, _ in s["trend"]], list(range(2, 61, 2)))
            self.assertEqual(len(Path(s["automaticTest"]["samplePath"]).read_text(encoding="utf-8-sig").splitlines()), 31)

    def test_worker_crash_recovers_durable_prefix_without_reenabling(self):
        for n in range(1, 5):
            self.setup_channel(n, duration_ms=60000, interval_ms=1000)
            self.command(n, "automatic.start")
        self.wait(lambda: all(self.state(n)["automaticTest"]["savedPointCount"] >= 2 for n in range(1, 5)))
        before = self.state(1)
        others = [self.state(n)["collected"] for n in range(2, 5)]
        lane = self.b.aging.lanes[1]
        lane.process.terminate()  # This process was spawned with simulated_worker only.
        self.wait(lane.restartable)
        self.assertFalse(self.state(1)["safety"]["shutdown"]["confirmed"])
        with patch("tauri_bridge.aging.serve", simulated_worker):
            self.b.dispatch("aging.open", {"restart": 1, "runtimeId": before["backend"]["runtimeId"]})
        self.wait(lambda: self.state(1))
        snap = self.state(1)
        self.assertTrue(snap["recovery"]["locked"])
        self.assertFalse(snap["devices"]["powerSupply"]["connected"])
        with self.assertRaisesRegex(RuntimeError, "核查实体电源"):
            self.command(1, "automatic.start")
        info, = snap["recovery"]["records"]
        self.assertGreaterEqual(info["count"], before["automaticTest"]["savedPointCount"])
        saved = self.command(1, "recovery.export", id=info["id"])
        self.assertTrue(Path(saved["recovery"]["report"]).is_file())
        self.assertTrue(saved["recovery"]["locked"])
        with self.assertRaises(RuntimeError):
            self.command(1, "recovery.confirmOff", panelOff=False)
        acknowledged = self.command(1, "recovery.confirmOff", panelOff=True)
        self.assertFalse(acknowledged["recovery"]["locked"])
        self.assertFalse(acknowledged["devices"]["powerSupply"]["connected"])
        self.wait(lambda: all(self.state(n)["collected"] > others[n-2] for n in range(2, 5)))
        self.b.dispatch("app.stopAll", {})

    def test_supply_loss_before_first_record_and_off_failure(self):
        self.setup_channel(1, duration_ms=120000, interval_ms=60000)
        self.command(1, "automatic.start")
        self.wait(lambda: self.state(1)["feedbackAgeS"] is not None)
        (self.root / "off1").touch()
        (self.root / "fail-voltage1").touch()
        try:
            self.wait(lambda: self.state(1)["automaticTest"]["state"] == "completed")
            snap = self.state(1)
            self.assertEqual(snap["collected"], 0)
            self.assertIn("模拟电源通信中断", snap["automaticTest"]["terminalReason"])
            self.assertFalse(snap["safety"]["shutdown"]["confirmed"])
            self.assertEqual(snap["automaticTest"]["terminalOutcome"], "shutdown_unconfirmed")
            self.assertTrue(snap["devices"]["powerSupply"]["connected"])
        finally:
            (self.root / "off1").unlink()
            self.b.dispatch("app.stopAll", {})

    def test_independent_hold_stop_failure_export_and_next(self):
        for n in range(1, 5):
            self.setup_channel(n, duration_ms=9000, interval_ms=4500)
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
            self.assertFalse(s["devices"]["powerSupply"]["connected"])
            self.assertEqual(s["configuration"]["sn"], f"SN{n}")
            self.assertTrue(Path(s["automaticTest"]["exportPath"]).is_file())
            self.assertEqual(s["trend"][0], [4.5, 10.123456789 + n])
            if n in {1, 4}:
                self.assertEqual(s["automaticTest"]["terminalOutcome"], "succeeded")
                self.assertEqual(len(s["trend"]), 2)
            else:
                self.assertNotEqual(s["automaticTest"]["terminalOutcome"], "succeeded")
        self.assertEqual(self.command(1, "automatic.nextDevice")["configuration"]["sn"], "")
        self.assertEqual(self.state(4)["configuration"]["sn"], "SN4")

    def test_window_close_cannot_stop_aging_and_unlocks_only_after_last_lane(self):
        def locked(view):
            return self.b.snapshot({"view": view})["safety"]["agingLocked"]

        def blocked():
            with patch.object(self.b, "_shutdown", side_effect=AssertionError("close must not stop outputs")):
                result = self.b.dispatch("app.shutdown", {"windowClose": True})
            self.assertTrue(result["agingBlocked"])
            self.assertFalse(result["shutdownConfirmed"])
            self.assertFalse(result["shutdown"]["requested"])

        self.assertFalse(locked("automatic"))
        self.setup_channel(2, duration_ms=60000)
        self.assertTrue(locked("data"))
        blocked()
        self.setup_channel(4, duration_ms=60000)
        for n in (2, 4):
            self.command(n, "automatic.start")
        self.wait(lambda: all(self.state(n)["trend"] for n in (2, 4)))
        blocked()
        blocked()
        self.assertTrue(locked("automatic"))
        for n in (2, 4):
            self.assertTrue(self.state(n)["devices"]["powerSupply"]["outputEnabled"])
            self.assertFalse(self.state(n)["safety"]["shutdown"]["requested"])
        self.b.dispatch("aging.stop", {"lane": 2})
        self.assertTrue(locked("data"))
        blocked()
        self.assertTrue(self.state(4)["devices"]["powerSupply"]["outputEnabled"])
        self.b.dispatch("aging.stop", {"lane": 4})
        self.wait(lambda: not locked("automatic"))
        self.assertTrue(self.b.dispatch("app.shutdown", {"windowClose": True})["shutdownConfirmed"])

    def test_window_close_guards_pending_start_and_unconfirmed_shutdown(self):
        manager = self.b.aging
        with manager.lock:
            lane = manager.lanes[3]
            with patch.object(lane, "outbound"):
                lane.send("automatic.start", {}, 0)
                self.assertTrue(manager.window_locked())
                lane.pending.clear()
                lane.energizing = None
        with manager.window_close() as allowed:
            self.assertTrue(allowed)
            with self.assertRaisesRegex(ValueError, "工位未就绪"):
                self.command(3, "automatic.start")
        self.setup_channel(3)
        (self.root / "off3").touch()
        with self.assertRaises(RuntimeError):
            self.b.dispatch("aging.stop", {"lane": 3})
        self.assertTrue(self.b.dispatch("app.shutdown", {"windowClose": True})["agingBlocked"])
        (self.root / "off3").unlink()
        self.b.dispatch("aging.stop", {"lane": 3})
        self.assertFalse(manager.window_locked())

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
