"""COTEK AEK-3000-200. All serial traffic, including output writes, is simulated."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from combined_test.cotek_power_supply import CotekPowerSupply, probe_cotek_serial_resource
from combined_test.models import PowerMeterReading
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings


class CotekInstrument:
    """Replicate the instrument's padded ASCII records and second CRLF prompt."""

    def __init__(self):
        self.commands = []
        self.lines = []
        self.override = {}
        self.power = 0
        self.si = 15.75
        self.sv = 200
        self.closed = False

    def flush(self, _mode):
        # Fail the test if a successful query leaves a prompt unread.
        if self.lines:
            raise AssertionError("unconsumed reply")

    def close(self):
        self.closed = True

    def write(self, cmd):
        self.commands.append(cmd)
        if cmd in self.override:
            self.lines.extend(self.override[cmd])
            return
        if cmd in ("POWER 0", "POWER 1"):
            self.power = 2 + int(cmd[-1])
        elif cmd.startswith("SV "):
            self.sv = float(cmd[3:])
        elif cmd.startswith("SI "):
            self.si = float(cmd[3:])
        elif cmd != "ADDS 1":
            result = {
                "DEVI?": "01:COTEK, AEK Series,            ",
                "INFO 1": "AEK-3000,       ",
                "RATE?": "200.00V 15.00A",
                "INFO 5": "T1234567890     ",
                "POWER 2": str(self.power),
                "RI?": f"{self.si if self.power == 3 else 0:.2f}A",
                "RV?": "64.31V" if self.power == 3 else "0.00V",
                "SI?": f"{self.si:.2f}A",
                "SV?": f"{self.sv:.2f}V",
            }[cmd]
            self.lines.append((result + "\r\n").encode())
        self.lines.append(b"=>\r\n")

    def read_raw(self):
        if not self.lines:
            raise TimeoutError("no reply")
        return self.lines.pop(0)


class CotekTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = JsonSettings(Path(temp.name) / "settings.json")
        self.backend = HeadlessBackend(self.settings)
        self.addCleanup(self.backend.export_worker.graceful_stop, 2)
        self.st = self.backend.runtime
        self.port = CotekInstrument()
        self.manager = MagicMock()
        self.manager.open_resource.return_value = self.port
        lease = patch("tools.visa_session._default_pool._factory", return_value=self.manager)
        lease.start()
        self.addCleanup(lease.stop)
        self.backend.dispatch("app.configure", {
            "powerSupplyKind": "cotek", "cotekResource": "ASRL9::INSTR", "targetCurrentA": 15,
            "rampDownIntervalS": 0, "rampDownStepA": 2, "powerMeterResource": "ASRL8::INSTR",
        })
        self.addCleanup(self.cleanup_supply)

    def cleanup_supply(self):
        self.st._tdk_voltage_burst_stop.set()
        for thread in (self.st._tdk_voltage_burst_thread, self.st._manual_power_supply_refresh_thread):
            if thread:
                thread.join(2)
        if self.st.power_supply_controller:
            self.st.power_supply_controller.disconnect_device()

    def enable(self):
        self.st.connect_power_supply()
        self.st.set_voltage({"voltageV": 75.12})
        self.st.set_output({"enabled": True})

    def scan(self):
        with patch("tauri_bridge.device_discovery.list_tdk_serial_resources",
                   return_value=["ASRL8::INSTR", "ASRL9::INSTR"]):
            self.backend.dispatch("device.refresh", {"device": "powerSupply"})
            worker = self.backend.power_supply_detect_thread
            if worker:
                self.assertTrue(worker.wait(3000))

    def test_discovery_skips_meter_persists_match_and_never_changes_output(self):
        self.st.configure({"cotekResource": ""})
        self.scan()
        self.manager.open_resource.assert_called_once_with("ASRL9::INSTR")
        self.assertEqual(self.backend.power_supply_resources, ["ASRL9::INSTR"])
        self.assertEqual(self.settings.get("runtime/configuration")["cotekResource"], "ASRL9::INSTR")
        self.assertEqual(self.port.commands, ["ADDS 1", "DEVI?", "INFO 1", "RATE?", "INFO 5"])
        self.assertEqual((self.port.baud_rate, self.port.data_bits, self.port.write_termination), (4800, 8, "\r\n"))
        self.assertTrue(self.port.closed)
        self.backend.dispatch("app.configure", {"cotekAddress": 0})
        self.assertFalse(self.backend.power_supply_resources)

    def test_recent_scan_saves_three_round_trips_but_refreshes_state_and_current(self):
        self.st.configure({"cotekResource": ""})
        self.scan()
        self.port.commands.clear()
        self.port.power, self.port.si = 3, 2.34
        self.st.connect_power_supply()
        self.assertEqual(self.port.commands, ["ADDS 1", "INFO 5", "POWER 2", "RI?"])
        self.assertEqual(self.st.latest_power_supply_output_current_a, 2.34)
        self.assertTrue(self.st.shutdown_requested)
        self.assertFalse(self.st.shutdown_confirmed)
        self.assertIsNone(self.st.power_supply_controller.applied_voltage_v)

    def test_changed_serial_rejects_connection_and_discards_previous_verification(self):
        self.scan()
        self.port.commands.clear()
        self.port.override["INFO 5"] = [b"OTHER000123\r\n", b"=>\r\n"]
        with self.assertRaisesRegex(RuntimeError, "序列号"):
            self.st.connect_power_supply()
        self.assertEqual(self.port.commands, ["ADDS 1", "INFO 5"])
        self.assertIsNone(self.st.power_supply_controller)
        self.port.commands.clear()
        self.port.override.clear()
        self.st.connect_power_supply()
        self.assertIn("RATE?", self.port.commands)

    def test_failed_rescan_or_changed_resource_requires_full_identification(self):
        self.scan()
        self.st.configure({"cotekResource": "ASRL7::INSTR"})
        self.st.connect_power_supply()
        self.assertEqual(self.port.commands.count("DEVI?"), 2)
        self.st.disconnect_power_supply()
        self.st.configure({"cotekResource": "ASRL9::INSTR"})
        self.scan()
        self.port.override["ADDS 1"] = []
        self.scan()
        self.port.override.clear()
        self.port.commands.clear()
        self.st.connect_power_supply()
        self.assertIn("RATE?", self.port.commands)

    def test_address_change_invalidates_scan_even_when_switched_back(self):
        self.scan()
        self.st.configure({"cotekAddress": 2})
        self.st.configure({"cotekAddress": 1})
        self.port.commands.clear()
        self.st.connect_power_supply()
        self.assertIn("DEVI?", self.port.commands)
        self.assertIn("RATE?", self.port.commands)

    def test_failed_live_current_read_discards_scan_and_releases_port(self):
        self.scan()
        self.port.override["RI?"] = []
        with self.assertRaisesRegex(RuntimeError, "RI"):
            self.st.connect_power_supply()
        self.assertTrue(self.port.closed)
        self.assertIsNone(self.st.power_supply_controller)
        self.port.override.clear()
        self.port.commands.clear()
        self.st.connect_power_supply()
        self.assertIn("RATE?", self.port.commands)

    def test_reconnect_does_not_extend_five_minute_window_or_restore_voltage(self):
        with patch("combined_test.cotek_power_supply.monotonic", return_value=100):
            self.st.connect_power_supply()
        self.st.set_voltage({"voltageV": 60})
        self.st.disconnect_power_supply()
        self.port.commands.clear()
        with patch("combined_test.cotek_power_supply.monotonic", return_value=399):
            self.st.connect_power_supply()
        self.assertEqual(self.port.commands, ["ADDS 1", "INFO 5", "POWER 2", "RI?"])
        with self.assertRaisesRegex(ValueError, "电压"):
            self.st.set_output({"enabled": True})
        self.st.disconnect_power_supply()
        self.port.commands.clear()
        with patch("combined_test.cotek_power_supply.monotonic", return_value=400):
            self.st.connect_power_supply()
        self.assertEqual(self.port.commands, ["ADDS 1", "DEVI?", "INFO 1", "RATE?", "INFO 5", "POWER 2", "RI?"])

    def test_bad_address_or_model_and_incomplete_replies_fail_closed(self):
        for cmd, lines in [
            ("DEVI?", [b"02:COTEK, AEK Series,\r\n", b"=>\r\n"]),
            ("RATE?", [b"300.00V 10.00A\r\n", b"=>\r\n"]),
            ("INFO 1", [b"AEK-3000,\r\n"]),
            ("ADDS 1", [b"\xb5\xeb\x8d\x05"]),
            ("ADDS 1", [b"?>\r\n"]),
        ]:
            with self.subTest(cmd=cmd, lines=lines):
                self.port.override = {cmd: lines}
                self.assertFalse(probe_cotek_serial_resource("ASRL9::INSTR", address=1))
                self.assertEqual(self.port.commands[-1], cmd)
                self.assertTrue(self.port.closed)
        self.assertNotIn("POWER 1", self.port.commands)
        for address in (-1, 8, 1.1, True):
            with self.assertRaises(ValueError):
                CotekPowerSupply("ASRL9::INSTR", address)

    def test_manual_path_and_settings(self):
        device = self.backend.dispatch("powerSupply.connect", {})["devices"]["powerSupply"]
        self.assertEqual(device["maximumCurrentA"], 15)
        self.assertFalse(device["outputEnabled"])
        self.assertEqual((self.port.power, self.port.si, self.port.sv), (0, 15.75, 200))
        with self.assertRaisesRegex(ValueError, "断开"):
            self.st.configure({"cotekAddress": 2})
        with self.assertRaisesRegex(ValueError, "电压"):
            self.st.set_output({"enabled": True})
        with self.assertRaisesRegex(ValueError, "开启"):
            self.st.set_current({"currentA": 1})
        for voltage in (-1, 200.01, 1.234):
            with self.assertRaises(ValueError):
                self.st.set_voltage({"voltageV": voltage})
        self.backend.dispatch("powerSupply.setVoltage", {"voltageV": 72.25})
        self.assertEqual(self.settings.get("runtime/configuration")["cotekVoltageV"], 72.25)
        self.assertEqual(self.st._device_snapshots()[0].settings,
                         {"serialNumber": "T1234567890", "address": 1, "voltageV": 72.25})
        self.backend.dispatch("powerSupply.setOutput", {"enabled": True})
        self.assertLess(self.port.commands.index("SI 0.00"), self.port.commands.index("POWER 1"))
        self.assertEqual((self.port.si, self.port.power), (0, 3))
        self.backend.dispatch("powerSupply.setCurrent", {"currentA": 3.21, "workflow": "manual"})
        self.assertEqual(self.st.active_current_a, 3.21)
        for current in (-1, 15.01, 0.001):
            with self.assertRaises(ValueError):
                self.st.set_current({"currentA": current})
        self.assertEqual(self.port.si, 3.21)
        self.backend.dispatch("powerSupply.setOutput", {"enabled": False})
        self.assertTrue(self.st.shutdown_confirmed)
        self.assertEqual((self.port.power, self.port.si), (2, 0))

    def test_existing_output_requires_shutdown_instead_of_adopting_it(self):
        self.port.power = 1
        self.st.connect_power_supply()
        self.assertEqual(self.port.power, 1)
        self.assertTrue(self.st.shutdown_requested)
        self.assertFalse(self.st.shutdown_confirmed)
        with self.assertRaisesRegex(RuntimeError, "尚未确认"):
            self.st.set_current({"currentA": 1})
        self.st.safe_ramp_down()
        self.assertLess(self.port.commands.index("POWER 0"), self.port.commands.index("SI 0.00"))
        self.assertTrue(self.st.shutdown_confirmed)

    def test_enable_cancelled_during_preflight_never_sends_on(self):
        self.st.connect_power_supply()
        self.st.set_voltage({"voltageV": 20})
        original = self.port.write

        def interrupt(command):
            original(command)
            if command == "SV?":
                self.st.command_safety.invalidate()

        with patch.object(self.port, "write", side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, "安全停止"):
                self.st.set_output({"enabled": True})
        self.assertNotIn("POWER 1", self.port.commands)

    def test_lost_on_reply_blocks_reenable_and_preserves_handle_for_off(self):
        self.st.connect_power_supply()
        self.st.set_voltage({"voltageV": 20})
        self.port.override["POWER 1"] = []
        with self.assertRaisesRegex(RuntimeError, "no reply"):
            self.st.set_output({"enabled": True})
        self.assertIsNone(self.st.power_supply_controller.output_enabled)
        with self.assertRaisesRegex(RuntimeError, "尚未确认"):
            self.st.set_output({"enabled": True})
        self.assertEqual(self.port.commands.count("POWER 1"), 1)
        self.st.safe_ramp_down()
        self.assertTrue(self.st.shutdown_confirmed)

    def test_automatic_rejects_unrepresentable_values_before_rounding(self):
        for field, value in (("initialCurrentA", 0.001), ("targetCurrentA", 15.001), ("currentStepA", 0.104)):
            with self.subTest(field=field):
                before = self.st.configuration[field]
                self.st.configure({field: value})
                with self.assertRaises(ValueError):
                    self.st._automatic_settings()
                self.st.configure({field: before})
        with self.assertRaises(ValueError):
            self.st.configure({"rampDownStepA": 0.004})

    def test_scan_reservation_and_address_validation(self):
        for invalid in (-1, 1.5, True, 8):
            with self.assertRaises(ValueError):
                self.st.configure({"cotekAddress": invalid})
        with patch.object(self.backend, "power_supply_detect_thread", object()):
            with self.assertRaisesRegex(RuntimeError, "正在识别"):
                self.st.connect_power_supply()
        self.manager.open_resource.assert_not_called()

    def test_stale_voltage_cannot_enable(self):
        self.st.connect_power_supply()
        self.st.set_voltage({"voltageV": 20})
        self.port.sv = 200
        with self.assertRaisesRegex(RuntimeError, "开启前"):
            self.st.set_output({"enabled": True})
        self.assertNotIn("POWER 1", self.port.commands)

    def test_failed_readback_blocks_further_current_until_shutdown(self):
        self.enable()
        self.port.override["SI?"] = [b"0.00A\r\n", b"=>\r\n"]
        with self.assertRaisesRegex(RuntimeError, "回读"):
            self.st.set_current({"currentA": 3})
        self.assertEqual(self.st.active_current_a, 0)
        self.assertFalse(self.st.shutdown_confirmed)
        with self.assertRaisesRegex(RuntimeError, "尚未确认"):
            self.st.set_current({"currentA": 4})
        self.port.override.clear()
        self.st.safe_ramp_down()
        self.assertEqual(self.port.commands.count("SI 3.00"), 1)
        self.assertTrue(self.st.shutdown_confirmed)

    def test_unknown_switch_state_and_invalid_current_retain_handle(self):
        self.enable()
        self.port.override["POWER 0"] = []
        with self.assertRaisesRegex(RuntimeError, "no reply"):
            self.st.disconnect_power_supply()
        self.assertIsNone(self.st.power_supply_controller.output_enabled)
        self.assertFalse(self.port.closed)
        self.port.override = {"RI?": [b"wrong\r\n", b"=>\r\n"]}
        with self.assertRaisesRegex(RuntimeError, "读数无效"):
            self.st.disconnect_power_supply()
        self.assertTrue(self.st.shutdown_output_off_confirmed)
        self.assertFalse(self.st.shutdown_confirmed)
        self.assertFalse(self.port.closed)
        self.port.override.clear()
        self.st.disconnect_power_supply()
        self.assertTrue(self.port.closed)

    def test_automatic_plan_limits_and_voltage_gate(self):
        self.enable()
        self.st.configure({"targetCurrentA": 15.01})
        with self.assertRaises(ValueError):
            self.st._automatic_settings()
        self.st.configure({"selectedScriptId": "hold-points", "currentPlanMode": "custom", "targetCurrentA": 15,
                           "customCurrentPoints": [{"currentA": 15.01, "dwellS": 30}]})
        with self.assertRaises(ValueError):
            self.st._automatic_settings()
        self.st.configure({"customCurrentPoints": [{"currentA": 15, "dwellS": 30}]})
        self.assertTrue(self.st._automatic_settings().custom_hold_ramp_enabled)
        self.st.configure({"cotekVoltageV": 80})
        self.assertIn("cotek_voltage_unconfirmed", [b["code"] for b in self.st.automatic_readiness()["blockers"]])

    def test_manual_record_and_app_shutdown(self):
        self.enable()
        st = self.st
        st.configure({"sn": "COTEK-MANUAL", "outputDir": str(self.settings.path.parent)})
        st.set_manual_current({"currentA": 2})
        st.power_meter_reader = MagicMock(is_ready=True)
        st.latest_power = PowerMeterReading(elapsed_s=5, power_w=4, stable=True, stable_span_w=0.02,
                                           stable_window_s=3, stable_median_w=4, stability_generation=1)
        st.latest_power_received_monotonic_s = time.monotonic()
        st.recorded_manual_stable_current_a = 2
        st.recorded_manual_stability_generation = 1
        st._record_manual_voltage_point(st.power_supply_controller.read_output_voltage())
        record = st.record_store.snapshot()[0]
        self.assertEqual((record.current_a, record.voltage_v), (2, 64.31))
        self.assertAlmostEqual(record.efficiency, 4 / 2 / 64.31)
        st.power_meter_reader = None
        self.assertTrue(self.backend.dispatch("app.shutdown", {})["shutdownConfirmed"])
        self.assertEqual((self.port.power, self.port.si), (2, 0))

    def test_automatic_points_raw_voltage_and_safe_ramp(self):
        self.enable()
        st = self.st
        st.power_meter_reader = MagicMock(is_ready=True)
        reading = PowerMeterReading(elapsed_s=5, power_w=4, stable=True, stable_span_w=0.02,
                                    stable_window_s=3, stable_median_w=4, stability_generation=1)
        with (patch.object(st, "_wait_for_automatic_acquisition"),
              patch.object(st, "_wait_for_automatic_stability", return_value=(reading, None, 1, 0)),
              patch.object(st, "_wait_for_automatic_stable_hold", return_value=(reading, None))):
            st.start_automatic({"sn": "COTEK-AUTO", "outputDir": str(self.settings.path.parent),
                                "initialCurrentA": 2, "currentStepA": 2, "targetCurrentA": 6})
            st._automatic_thread.join(5)
            self.assertFalse(st._automatic_thread.is_alive(), st.automatic_detail)
        self.assertEqual(st.automatic_terminal_outcome, "succeeded", st.automatic_detail)
        self.assertEqual([(row.current_a, row.voltage_v) for row in st.record_store.snapshot()],
                         [(2, 64.31), (4, 64.31), (6, 64.31)])
        self.backend.export_worker.graceful_stop(5)
        self.assertTrue(st.record_store.workbook_path.is_file(), st.export_error)
        self.assertEqual([cmd for cmd in self.port.commands if cmd.startswith("SI ")],
                         ["SI 0.00", "SI 2.00", "SI 4.00", "SI 6.00", "SI 4.00", "SI 2.00", "SI 0.00"])
        self.assertTrue(st.shutdown_confirmed)
        self.assertEqual(self.port.power, 2)
