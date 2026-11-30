import json
import tempfile
import unittest
from contextlib import nullcontext
from functools import reduce
from operator import xor
from pathlib import Path
from unittest.mock import MagicMock, patch

from openpyxl import load_workbook

from combined_test.automation import AutomaticTestState
from combined_test.excel_export import ExcelTestRecord
from combined_test.tec_controller import TecController
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.protocol import PROTOCOL_VERSION
from tauri_bridge.service import BridgeService
from tauri_bridge.settings import JsonSettings


class SimulatedTecPort:
    def __init__(self):
        self.requests = []
        self.pending = bytearray()
        self.measured = {1: 2536, 2: -371}
        self.targets = {1: 2500, 2: 2000}
        self.enabled = {1: False, 2: False}
        self.alarms = [0, 0]
        self.echo_writes = True
        self.ignore_enable = set()
        self.bad_checksum = False
        self.closed = False

    def flush(self, _operation):
        self.pending.clear()

    def close(self):
        self.closed = True

    def write_raw(self, frame):
        self.requests.append(frame)
        payload = frame[4:-3]
        if (frame[:3], frame[3], frame[-3], frame[-2:]) != (
            b"\xaa\xbb\x00", len(payload), reduce(xor, payload), b"\xef\xf0"
        ):
            raise AssertionError(f"Invalid host frame: {frame.hex(' ')}")
        command = payload[0]
        channel = payload[1] if len(payload) > 1 else None
        if command == 0xA1:
            self.targets[channel] = (-1 if payload[2] else 1) * int.from_bytes(payload[3:], "big")
        elif command == 0xA9 and channel not in self.ignore_enable:
            self.enabled[channel] = bool(payload[2])

        if command in (0xA1, 0xA9):
            if self.echo_writes:
                self.reply(payload)
        elif command == 0xBB:
            self.reply(payload + bytes(self.alarms))
        elif command == 0xB9:
            self.reply(payload + bytes([self.enabled[channel]]))
        else:
            cents = {0xB0: self.measured[channel], 0xB1: self.targets[channel], 0xB2: 4500, 0xB3: -2000}[command]
            self.reply(payload + bytes([int(cents < 0)]) + abs(cents).to_bytes(2, "big"))
        return len(frame)

    def reply(self, payload):
        self.pending += b"\xcc\xdd\x00" + bytes([len(payload)]) + payload
        self.pending += bytes([reduce(xor, payload) ^ int(self.bad_checksum)]) + b"\xef\xf0"

    def read_bytes(self, count):
        if len(self.pending) < count:
            raise TimeoutError("TEC response timeout")
        data = bytes(self.pending[:count])
        del self.pending[:count]
        return data


class SimulatedVisaManager:
    def __init__(self, port):
        self.port = port
        self.opens = []

    def list_resources(self, pattern):
        if pattern != "ASRL?*::INSTR":
            raise AssertionError("TEC discovery must only enumerate serial ports")
        return ("ASRL3::INSTR",)

    def open_resource(self, resource, **options):
        self.opens.append((resource, options))
        return self.port


class TecControllerTests(unittest.TestCase):
    def test_manual_example_and_signed_channel_two_readback(self):
        port = SimulatedTecPort()
        controller = TecController(port)
        controller.set_temperature(1, 25.0, lambda: None)
        self.assertIn(bytes.fromhex("AA BB 00 05 A1 01 00 09 C4 6D EF F0"), port.requests)
        port.echo_writes = False
        controller.set_temperature(2, -3.71, lambda: None)
        self.assertEqual(port.targets, {1: 2500, 2: -371})
        self.assertEqual(controller.read_temperature(0xB0, 2), -3.71)

    def test_setpoint_checks_limits_precision_and_safety_before_writing(self):
        port = SimulatedTecPort()
        controller = TecController(port)
        for target in (-20.01, 45.01, 20.001):
            with self.subTest(target=target), self.assertRaises(ValueError):
                controller.set_temperature(1, target, lambda: None)

        def invalidated():
            raise RuntimeError("command invalidated")

        with self.assertRaisesRegex(RuntimeError, "command invalidated"):
            controller.set_temperature(1, 23, invalidated)
        self.assertFalse(any(frame[4] == 0xA1 for frame in port.requests))

    def test_rejects_bad_checksum_and_mismatched_readback(self):
        port = SimulatedTecPort()
        controller = TecController(port)
        port.bad_checksum = True
        with self.assertRaisesRegex(RuntimeError, "校验"):
            controller.read_alarms()
        port.bad_checksum = False
        port.ignore_enable.add(2)
        with self.assertRaisesRegex(RuntimeError, "回读不匹配"):
            controller.set_enabled(2, True)


class TecBridgeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.backend = HeadlessBackend(JsonSettings(self.root / "settings.json"))
        self.addCleanup(self.backend.export_worker.graceful_stop)
        self.service = BridgeService(self.backend)
        self.port = SimulatedTecPort()
        self.manager = SimulatedVisaManager(self.port)
        visa = patch("combined_test.tec_controller.visa_resource_manager", side_effect=lambda: nullcontext(self.manager))
        visa.start()
        self.addCleanup(visa.stop)
        self.addCleanup(self.close_tec)

    def close_tec(self):
        self.port.bad_checksum = False
        self.port.ignore_enable.clear()
        self.backend.tec.stop(disconnect=True)

    def request(self, method, **params):
        request = {"v": PROTOCOL_VERSION, "id": "tec-test", "method": method, "params": params}
        return self.service.handle_line(json.dumps(request))

    def connect(self, **context):
        scan = self.request("tec.refresh", **context)
        self.assertTrue(scan["ok"], scan)
        self.assertEqual(scan["result"]["tec"]["resources"], ("ASRL3::INSTR",))
        self.assertEqual(self.manager.opens, [])
        result = self.request("tec.connect", resource="ASRL3::INSTR", **context)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["result"]["tec"]["connected"])
        self.assertEqual(self.manager.opens[0][1]["access_mode"], 1)  # VISA exclusive lock
        self.assertFalse(any(frame[4] < 0xB0 for frame in self.port.requests))

    def test_full_manual_workflow_keeps_channels_independent(self):
        self.connect()
        result = self.request("tec.setTemperature", channel=2, targetC=-10.25)
        channels = result["result"]["tec"]["channels"]
        self.assertEqual([item["targetC"] for item in channels], [25.0, -10.25])
        self.assertEqual([item["measuredC"] for item in channels], [25.36, -3.71])
        self.port.alarms[0] = 1
        self.assertFalse(self.request("tec.setEnabled", channel=1, enabled=True)["ok"])
        self.assertTrue(self.request("tec.setEnabled", channel=2, enabled=True)["ok"])
        self.assertFalse(self.request("tec.disconnect")["ok"])
        self.assertTrue(self.request("tec.setEnabled", channel=2, enabled=False)["ok"])
        self.assertFalse(self.request("tec.disconnect")["result"]["tec"]["connected"])
        self.assertTrue(self.port.closed)

    def test_automatic_tec_settings_are_available_before_the_run_without_changing_readiness(self):
        context = {"workflow": "automatic", "view": "automatic"}
        readiness = self.backend.runtime.automatic_readiness()
        self.connect(**context)
        result = self.request("tec.setTemperature", channel=1, targetC=26.25, **context)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"]["tec"]["channels"][0]["targetC"], 26.25)
        self.assertEqual(result["result"]["automaticTest"]["readiness"], readiness)

        self.backend.runtime.automatic.set_state(AutomaticTestState.WAITING_STABLE)
        rejected = self.request("tec.setTemperature", channel=1, targetC=27.0, **context)
        self.assertEqual(rejected["error"]["code"], "control_conflict")
        self.assertEqual(self.port.targets[1], 2625)
        tec = self.request("app.snapshot", view="automatic")["result"]["tec"]
        self.assertEqual(tec["channels"][0]["measuredC"], 25.36)

    def test_test_temperature_uses_enabled_setpoints_and_preserves_both_channels(self):
        self.connect()
        self.assertIsNone(self.backend.tec.snapshot()["testTemperatureC"])
        self.assertTrue(self.request("tec.setTemperature", channel=2, targetC=25.0)["ok"])
        self.assertIsNone(self.backend.tec.snapshot()["testTemperatureC"])
        for channel in (1, 2):
            self.assertTrue(self.request("tec.setEnabled", channel=channel, enabled=True)["ok"])
            self.assertEqual(self.backend.tec.snapshot()["testTemperatureC"], "TEC25°C")
        self.assertTrue(self.request("tec.setTemperature", channel=2, targetC=-10.25)["ok"])
        self.assertEqual(self.backend.tec.snapshot()["testTemperatureC"], "TEC 1路25°C / 2路-10.25°C")
        self.assertTrue(self.request("tec.setEnabled", channel=1, enabled=False)["ok"])
        self.assertEqual(self.backend.tec.snapshot()["testTemperatureC"], "TEC-10.25°C")
        self.assertTrue(self.request("tec.setEnabled", channel=2, enabled=False)["ok"])
        self.assertIsNone(self.backend.tec.snapshot()["testTemperatureC"])

    def test_automatic_run_freezes_the_tec_setpoint_in_context_and_session(self):
        self.connect(workflow="automatic")
        self.assertTrue(self.request("tec.setEnabled", channel=1, enabled=True, workflow="automatic")["ok"])
        station = self.backend.runtime
        station.power_supply_controller = MagicMock(is_connected=True)
        station.configuration["powerMeterResource"] = "ASRL2::INSTR"
        station.power_meter_reader = MagicMock(is_ready=True)
        with patch("tauri_bridge.station_automatic.threading.Thread"):
            result = self.request(
                "automatic.start", sn="TEC-AUTO", outputDir=str(self.root), station="自动测试",
                testTemperatureC="水冷25°C", powerMeterResource="ASRL2::INSTR", workflow="automatic",
            )
        self.assertTrue(result["ok"], result)
        run_context = result["result"]["automaticTest"]["runContext"]
        self.assertEqual(run_context["testTemperatureC"], "TEC25°C")
        self.assertEqual(station.record_store.current_session.settings["testTemperatureC"], "TEC25°C")
        self.assertEqual(station.configuration["testTemperatureC"], "水冷25°C")

    def test_manual_excel_keeps_the_setpoint_used_by_unsaved_points(self):
        self.connect()
        self.assertTrue(self.request("tec.setEnabled", channel=1, enabled=True)["ok"])
        station = self.backend.runtime
        station.configuration.update(outputDir=str(self.root), sn="TEC-MANUAL", station="手动测试", testTemperatureC="水冷25°C")
        station._ensure_manual_recording_session()
        station.record_store.queue(ExcelTestRecord(
            current_a=2, voltage_v=10, power_w=4, efficiency=0.2,
            peak_wavelength_nm=976, centroid_nm=976, fwhm_nm=1, pib=0.9,
            wavelength=[], intensity=[], test_station="手动测试",
        ))
        self.assertTrue(self.request("tec.setTemperature", channel=1, targetC=30.0)["ok"])
        with self.assertRaisesRegex(ValueError, "TEC 控温条件"):
            station._ensure_manual_recording_session()
        result = self.request("manual.saveExcel")
        self.assertTrue(result["ok"], result)
        workbook = load_workbook(result["result"]["outputPath"], read_only=True)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook["测试数据"]["E1"].value, "TEC25°C")
        self.assertEqual(station.configuration["testTemperatureC"], "水冷25°C")

    def test_write_failure_clears_readings_without_releasing_the_port(self):
        self.connect()
        self.port.ignore_enable.add(1)
        result = self.request("tec.setEnabled", channel=1, enabled=True)
        self.assertFalse(result["ok"])
        tec = self.request("app.snapshot", view="manual")["result"]["tec"]
        self.assertEqual(tec["channels"], [])
        self.assertIn("回读不匹配", tec["error"])
        self.assertTrue(tec["connected"])
        self.assertEqual(tec["testTemperatureC"], "TEC温度未确认")

    def test_shutdown_retries_unconfirmed_tec_and_still_attempts_second_channel(self):
        self.connect()
        self.port.enabled = {1: True, 2: True}
        self.port.ignore_enable.add(1)
        shutdown = self.request("app.shutdown")["result"]
        self.assertFalse(shutdown["shutdownConfirmed"])
        self.assertIn("TEC 控温关闭未确认", shutdown["shutdown"]["reason"])
        self.assertEqual(self.port.enabled, {1: True, 2: False})
        self.assertFalse(self.port.closed)
        self.port.ignore_enable.clear()
        self.assertTrue(self.request("app.shutdown")["result"]["shutdownConfirmed"])
        self.assertTrue(self.port.closed)

    def test_does_not_remove_tec_cooling_when_supply_shutdown_is_unconfirmed(self):
        self.connect()
        self.port.enabled[1] = True
        with patch.object(self.backend.runtime, "_safe_ramp_down_impl", side_effect=RuntimeError("power supply timeout")):
            shutdown = self.request("app.shutdown")["result"]
        self.assertFalse(shutdown["shutdownConfirmed"])
        self.assertIn("主电源下电未确认", shutdown["shutdown"]["reason"])
        self.assertTrue(self.port.enabled[1])
        self.assertFalse(self.port.closed)


if __name__ == "__main__":
    unittest.main()
