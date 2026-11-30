"""XFR protocol and station integration using an in-memory VISA instrument."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from combined_test.sorensen_xfr_power_supply import SorensenXfrPowerSupply, probe_xfr_serial_resource
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings


class XfrPort:
    def __init__(self, identity="ID XFR 150-18 1.0"):
        self.identity = identity
        self.commands = []
        self.output = True
        self.voltage = 72.0
        self.current = 3.0
        self.closed = False
        self.stuck_output = False
        self.fail_query = None
        self.current_limit = 18.0
        self.error = 0
        self.responses = {"VMAX?": "VMAX 100 V", "HOLD?": "HOLD 0"}

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        self.closed = True

    def query(self, command):
        self.commands.append(command)
        if command == self.fail_query:
            raise TimeoutError("no XFR response")
        if command in self.responses:
            return self.responses[command]
        if command == "ERR?":
            error, self.error = self.error, 0
            return f"ERR {error}"
        return {
            "ID?": self.identity,
            "OUT?": f"OUT {int(self.output)}",
            "IOUT?": f"IOUT {self.current * 1000:g} mA" if self.output else "IOUT 0",
            "VOUT?": f"VOUT {self.voltage:g}V" if self.output else "VOUT 0",
        }[command]

    def write(self, command):
        self.commands.append(command)
        action, value = command.split()
        if action == "ISET":
            current = float(value)
            if current > self.current_limit:
                self.error = 6
            else:
                self.current = current
        elif action == "VSET":
            self.voltage = float(value)
        elif action == "OUT" and not self.stuck_output:
            self.output = value == "1"


class XfrManager:
    def __init__(self, port):
        self.port = port

    def open_resource(self, resource):
        if resource != "ASRL9::INSTR":
            raise ValueError("unknown simulated resource")
        return self.port

    def close(self):
        pass


class SorensenXfrTests(unittest.TestCase):
    def setUp(self):
        self.port = XfrPort()
        manager = XfrManager(self.port)
        lease = patch("tools.visa_session._default_pool._factory", return_value=manager)
        lease.start()
        self.addCleanup(lease.stop)
        self.supply = SorensenXfrPowerSupply("ASRL9::INSTR", 4800)
        self.addCleanup(self.supply.disconnect_device)

    def test_probe_only_identifies_model_and_uses_mra_framing(self):
        self.assertTrue(probe_xfr_serial_resource("ASRL9::INSTR", baud_rate=4800))
        self.assertEqual(self.port.commands, ["ID?"])
        self.assertTrue(self.port.closed)
        self.assertTrue(self.port.output)
        self.assertEqual((self.port.baud_rate, self.port.data_bits), (4800, 8))
        self.assertEqual((self.port.read_termination, self.port.write_termination), ("\n", "\n"))
        self.assertEqual(int(self.port.flow_control), 0)

    def test_wrong_model_receives_no_writes(self):
        for identity in ("ID XFR 150-180 1.0", "ID XFR 150-8 1.0", "TDK,XFR 150-18"):
            with self.subTest(identity=identity):
                self.port.identity = identity
                self.port.commands.clear()
                self.assertFalse(self.supply.connect_device()[0])
                self.assertEqual(self.port.commands, ["ID?"])
                self.assertTrue(self.port.closed)

    def test_connect_turns_off_stale_output_before_clearing_setpoints(self):
        self.assertTrue(self.supply.connect_device()[0])
        self.assertEqual(self.port.commands, ["ID?", "OUT 0", "OUT?", "HOLD?", "VMAX?",
                                             "ISET 0", "ERR?", "VSET 0", "ERR?"])
        self.assertFalse(self.supply.output_enabled)
        self.assertEqual((self.port.current, self.port.voltage), (0, 0))
        self.assertEqual(self.supply.maximum_voltage_v, 100)
        for value in (-0.1, float("nan"), 1.2345):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.supply.set_output_current(value)
        with self.assertRaises(ValueError):
            self.supply.set_output_voltage(150.1)
        self.supply.set_output_voltage(85.2)
        self.supply.set_output_current(2.345)
        self.supply.set_output_enabled(True)
        self.assertEqual(self.supply.read_output_voltage(), 85.2)
        self.assertEqual(self.supply.read_output_current(), 2.345)
        self.port.responses["IOUT?"] = "IOUT NaN"
        with self.assertRaisesRegex(RuntimeError, "无效读数"):
            self.supply.read_output_current()

    def test_connect_requires_output_off_and_hold_disabled(self):
        self.port.stuck_output = True
        self.assertIn("输出状态回读", self.supply.connect_device()[1])
        self.assertEqual(self.port.commands, ["ID?", "OUT 0", "OUT?"])
        self.port.stuck_output = False
        self.port.responses["HOLD?"] = "HOLD 1"
        self.assertIn("HOLD", self.supply.connect_device()[1])
        self.assertNotIn("ISET 0", self.port.commands)
        self.assertTrue(self.port.closed)


class XfrStationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = JsonSettings(Path(temp.name) / "settings.json")
        self.backend = HeadlessBackend(self.settings)
        self.addCleanup(self.backend.export_worker.graceful_stop, 2)
        self.station = self.backend.runtime
        self.port = XfrPort()
        manager = XfrManager(self.port)
        lease = patch("tools.visa_session._default_pool._factory", return_value=manager)
        lease.start()
        self.addCleanup(lease.stop)
        self.backend.dispatch("app.configure", {"powerSupplyKind": "xfr", "xfrResource": "ASRL9::INSTR",
                                                "rampDownIntervalS": 0})
        self.addCleanup(self.cleanup_supply)

    def cleanup_supply(self):
        self.station._tdk_voltage_burst_stop.set()
        thread = self.station._tdk_voltage_burst_thread
        if thread is not None:
            thread.join(2)
        if self.station.power_supply_controller:
            self.station.power_supply_controller.disconnect_device()

    def test_refresh_matches_model_and_persists_resource(self):
        self.station.configure({"xfrResource": "", "xfrBaudRate": 2400})
        with patch("tauri_bridge.device_discovery.list_tdk_serial_resources", return_value=["ASRL8::INSTR", "ASRL9::INSTR"]):
            self.backend.dispatch("device.refresh", {"device": "powerSupply"})
            thread = self.backend.power_supply_detect_thread
            if thread is not None:
                self.assertTrue(thread.wait(2000))
        self.assertEqual(self.backend.power_supply_resources, ["ASRL9::INSTR"])
        self.assertEqual(self.settings.get("runtime/configuration")["xfrResource"], "ASRL9::INSTR")
        self.assertEqual(self.port.baud_rate, 2400)
        self.assertEqual(self.port.commands, ["ID?"])

    def test_manual_settings_automatic_plan_and_app_shutdown(self):
        disconnected = self.backend.snapshot({})["devices"]["powerSupply"]
        self.assertIsNone(disconnected["maximumCurrentA"])
        connected = self.backend.dispatch("powerSupply.connect", {})["devices"]["powerSupply"]
        self.assertEqual(connected["label"], "Sorensen XFR 150-18")
        self.assertFalse(connected["outputEnabled"])
        self.assertIsNone(connected["maximumCurrentA"])
        self.assertIn("xfr_output_disabled", {b["code"] for b in self.station.automatic_readiness()["blockers"]})
        self.assertNotIn("invalid_test_settings", {b["code"] for b in self.station.automatic_readiness()["blockers"]})
        self.assertEqual(self.station._automatic_settings().target_current_a, 20)
        self.assertIsNone(self.station._automatic_settings().maximum_current_a)
        with self.assertRaisesRegex(ValueError, "断开"):
            self.station.configure({"xfrBaudRate": 4800})
        self.backend.dispatch("powerSupply.setVoltage", {"voltageV": 12.5})
        self.assertEqual(self.settings.get("runtime/configuration")["xfrVoltageV"], 12.5)
        self.assertEqual(self.station._device_snapshots()[0].resource, "ASRL9::INSTR")
        self.backend.dispatch("powerSupply.setOutput", {"enabled": True})
        self.backend.dispatch("powerSupply.setCurrent", {"currentA": 4})
        self.assertEqual(self.port.current, 4)
        self.assertTrue(self.backend.dispatch("app.shutdown", {})["shutdownConfirmed"])
        self.assertFalse(self.port.output)

    def test_device_rejects_over_limit_current_without_software_clamping(self):
        self.station.connect_power_supply()
        self.station.set_output({"enabled": True})
        self.station.set_current({"currentA": 12})
        try:
            with self.assertRaisesRegex(RuntimeError, "ERR 6"):
                self.station.set_current({"currentA": 20})
            attempt = self.port.commands.index("ISET 20")
            self.assertEqual(self.port.commands[attempt:attempt + 2], ["ISET 20", "ERR?"])
            self.assertEqual(self.port.current, 12)
            self.assertEqual(self.station.active_current_a, 12)
        finally:
            self.station.safe_ramp_down()

    def test_unconfirmed_output_keeps_handle_and_blocks_reenable(self):
        self.station.connect_power_supply()
        self.station.set_output({"enabled": True})
        self.port.stuck_output = True
        with self.assertRaisesRegex(RuntimeError, "输出状态回读"):
            self.station.disconnect_power_supply()
        self.assertFalse(self.station.shutdown_confirmed)
        self.assertFalse(self.port.closed)
        with self.assertRaisesRegex(RuntimeError, "尚未确认"):
            self.station.set_output({"enabled": True})
        self.port.stuck_output = False
        self.station.disconnect_power_supply()
        self.assertTrue(self.station.shutdown_confirmed)
        self.assertTrue(self.port.closed)

    def test_automatic_start_sets_point_and_ramps_down(self):
        self.station.connect_power_supply()
        self.station.set_output({"enabled": True})
        self.station.configure({"powerMeterResource": "ASRL3::INSTR"})
        self.station.power_meter_reader = MagicMock(is_ready=True)
        with patch("tauri_bridge.station_automatic.threading.Thread") as worker:
            self.station.start_automatic({
                "sn": "XFR-AUTO",
                "outputDir": str(self.settings.path.parent),
                "initialCurrentA": 6.0,
                "targetCurrentA": 6.0,
                "rampDownStepA": 2.0,
            })
            worker.return_value.start.assert_called_once_with()
        self.assertEqual(self.station.automatic.currents, (6.0,))
        self.station._set_automatic_current(6.0)
        self.assertEqual(self.port.current, 6.0)
        start = len(self.port.commands)
        self.station.safe_ramp_down()
        self.assertEqual(
            [command for command in self.port.commands[start:] if command.startswith(("ISET ", "OUT "))],
            ["ISET 4", "ISET 2", "ISET 0", "OUT 0"],
        )
        self.assertTrue(self.station.shutdown_confirmed)

    def test_lost_setpoint_ack_shuts_off_before_sending_new_setpoint(self):
        self.station.connect_power_supply()
        self.station.set_output({"enabled": True})
        self.port.fail_query = "ERR?"
        with self.assertRaisesRegex(TimeoutError, "no XFR response"):
            self.station.set_current({"currentA": 4})
        self.assertEqual(self.port.current, 4)
        self.assertFalse(self.station.shutdown_confirmed)
        self.port.fail_query = None
        start = len(self.port.commands)
        self.station.safe_ramp_down()
        self.assertEqual(self.port.commands[start:], ["OUT 0", "OUT?", "ISET 0", "ERR?", "IOUT?"])
        self.assertTrue(self.station.shutdown_confirmed)
