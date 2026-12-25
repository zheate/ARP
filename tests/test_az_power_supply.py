"""GreatBing AZ manual V1.0. All RTU traffic uses a simulated instrument."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from combined_test.az_power_supply import AzPowerSupply, scan_az_serial_resource
from combined_test.modbus_rtu import rtu_frame
from combined_test.models import PowerMeterReading
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings


class Instrument:
    def __init__(self):
        self.values = {0x60: b"AZ3000-250".ljust(16), 0x50: b"TEST-001".ljust(16),
                       0x3A: 250000, 0x3C: 12000, 0x1C: 0, 0x1D: 0, 0x1F: 0, 0x21: 0,
                       0x2E: 0, 0x30: 64312, 0x37: 0}
        self.units = {1: self.values}
        self.sent = []
        self.times = []
        self.ignore = self.corrupt = None
        self.closed = False

    def open(self, resource):
        self.closed = False
        return self

    def close(self):
        self.closed = True

    def flush(self, _operation):
        self.pending = b""

    def write_raw(self, frame):
        assert not self.closed
        self.sent.append(frame)
        self.times.append(time.perf_counter())
        assert frame == rtu_frame(frame[:-2]) and 1 <= frame[0] <= 15
        if frame[0] not in self.units:
            raise TimeoutError("VI_ERROR_TMO")
        unit = self.units[frame[0]]
        register = int.from_bytes(frame[2:4], "big")
        size = int.from_bytes(frame[4:6], "big") * 2
        if frame[1] == 3:
            value = unit[register]
            data = value if isinstance(value, bytes) else value.to_bytes(size, "big")
            response = bytes([frame[0], 3, len(data)]) + data
        else:
            assert frame[1] == 16 and size == frame[6] == len(frame[7:-2])
            assert register in (0x1C, 0x1D, 0x1F, 0x21)
            if register != self.ignore:
                unit[register] = int.from_bytes(frame[7:-2], "big")
            response = frame[:6]
        self.pending = rtu_frame(response)
        if self.corrupt:
            self.pending = self.corrupt(self.pending)

    def read_bytes(self, count):
        result, self.pending = self.pending[:count], self.pending[count:]
        return result

    @property
    def writes(self):
        return [(f[3], int.from_bytes(f[7:-2], "big")) for f in self.sent if f[1] == 16]


class AzTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.backend = HeadlessBackend(JsonSettings(self.directory / "settings.json"))
        self.addCleanup(self.backend.export_worker.graceful_stop, 2)
        self.st = self.backend.runtime
        self.port = Instrument()
        self.manager = MagicMock()
        self.manager.open_resource.side_effect = self.port.open
        lease = patch("tools.visa_session._default_pool._factory", return_value=self.manager)
        lease.start()
        self.addCleanup(lease.stop)
        self.backend.dispatch("app.configure", {
            "powerSupplyKind": "az", "azResource": "ASRL10::INSTR", "targetCurrentA": 12,
            "rampDownStepA": 2, "rampDownIntervalS": 0, "powerMeterResource": "ASRL8::INSTR",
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
        self.st.set_voltage({"voltageV": 120.123})
        self.st.set_output({"enabled": True})

    def scan(self):
        self.st.configure({"azResource": ""})
        with patch("tauri_bridge.device_discovery.list_tdk_serial_resources",
                   return_value=["ASRL8::INSTR", "ASRL10::INSTR"]):
            self.backend.dispatch("device.refresh", {"device": "powerSupply"})
            worker = self.backend.power_supply_detect_thread
            if worker:
                self.assertTrue(worker.wait(3000))
        self.manager.open_resource.assert_called_once_with("ASRL10::INSTR")
        self.assertEqual(self.st.configuration["azResource"], "ASRL10::INSTR")

    def test_shared_bus_scan_select_rename_and_reconnect(self):
        self.port.units[2] = {**self.port.values, 0x50: b"TEST-002".ljust(16)}
        self.scan()
        rows = self.backend.snapshot()["devices"]["powerSupply"]["identities"]
        self.assertEqual([(r["address"], r["serial"]) for r in rows], [(1, "TEST-001"), (2, "TEST-002")])
        self.assertEqual(self.backend.power_supply_resources, ["ASRL10::INSTR"])
        self.assertEqual(set(f[0] for f in self.port.sent), set(range(1, 16)))
        self.assertFalse(self.port.writes)
        self.backend.dispatch("app.configure", {"azAddress": 2})
        self.backend.dispatch("device.rename", {"device": "powerSupply", "key": rows[1]["key"],
                                                 "resource": rows[1]["resource"], "name": "右边"})
        self.assertEqual(self.backend.aliases.pins["az"].serial, "TEST-002")
        self.enable()
        self.assertIn("地址 2 · SN TEST-002", self.backend.snapshot()["devices"]["powerSupply"]["detail"])
        self.st.set_manual_current({"currentA": 1.25})
        self.assertEqual(self.port.units[2][29], 1250)
        self.assertEqual(self.port.units[1][29], 0)
        self.st.disconnect_power_supply()
        self.backend.dispatch("app.configure", {"azAddress": 1})
        self.st.connect_power_supply()
        self.assertEqual(self.st.power_supply_controller.serial_number, "TEST-001")
        self.st.disconnect_power_supply()
        self.backend.dispatch("app.configure", {"azAddress": 3})
        with self.assertRaisesRegex(ValueError, "未识别"):
            self.st.connect_power_supply()
        for i, frame in enumerate(self.port.sent[1:], 1):
            if frame[0] != self.port.sent[i - 1][0]:
                self.assertGreaterEqual(self.port.times[i] - self.port.times[i - 1], .100)

    def test_scan_skips_busy_address_and_yields_to_pending_shutdown(self):
        self.port.units[2] = {**self.port.values, 0x50: b"TEST-002".ljust(16)}
        self.enable()
        start = len(self.port.sent)
        waiting = threading.Event()
        supply = self.st.power_supply_controller

        def switch_off():
            waiting.set()
            supply.set_output_enabled(False)

        def delay_during_model(frame):
            if frame[0] == 2 and frame[3:].startswith(b"AZ3000-250"):
                requests.append(executor.submit(switch_off))
                self.assertTrue(waiting.wait(1))
            return frame

        requests = []
        with ThreadPoolExecutor(max_workers=1) as executor:
            self.port.corrupt = delay_during_model
            found = scan_az_serial_resource("ASRL10::INSTR", 9600, self.backend.az_bus, lambda _: None)
            requests[0].result(timeout=2)
        self.assertEqual([item.address for item in found], [2])
        frames = self.port.sent[start:]
        self.assertFalse(any(f[0] == 1 and f[3] == 0x60 for f in frames))
        off = next(i for i, f in enumerate(frames) if f[0] == 1 and f[1] == 16 and f[3] == 33)
        self.assertLess(off, next(i for i, f in enumerate(frames) if f[0] == 3))
        self.assertFalse(self.port.closed)
        self.assertFalse(self.port.values[33])

    def test_failed_address_cannot_replace_or_close_another_session(self):
        self.st.connect_power_supply()
        pool = self.backend.az_bus
        for address, baud in [(1, 9600), (2, 4800), (2, 9600)]:
            other = AzPowerSupply("ASRL10::INSTR", baud, address, bus_pool=pool)
            self.assertFalse(other.connect_device()[0])
            self.assertFalse(self.port.closed)
        self.assertEqual(self.st.power_supply_controller.read_output_voltage(), 64.312)
        self.assertFalse(self.port.writes)
        self.manager.open_resource.assert_called_once()

    def test_missing_selected_address_does_not_fall_back_to_neighbor(self):
        self.port.units[2] = self.port.units.pop(1)
        with patch("tauri_bridge.device_discovery.list_tdk_serial_resources", return_value=["ASRL10::INSTR"]):
            self.backend.dispatch("device.refresh", {"device": "powerSupply"})
            worker = self.backend.power_supply_detect_thread
            if worker:
                self.assertTrue(worker.wait(3000))
        self.assertEqual(self.st.configuration["azResource"], "")
        self.assertEqual(self.st.configuration["azAddress"], 1)
        with self.assertRaises(ValueError):
            self.st.connect_power_supply()
        self.assertFalse(self.port.writes)

    def test_read_only_discovery_and_connect(self):
        self.scan()
        self.assertEqual(self.backend.aliases.selected("az").serial, "TEST-001")
        self.st.connect_power_supply()
        self.assertEqual(self.port.baud_rate, 9600)
        self.assertEqual(self.st.power_supply_controller.read_output_voltage(), 64.312)
        self.assertFalse(self.st.power_supply_controller.output_enabled)
        with self.assertRaises(ValueError):
            self.st.configure({"azAddress": 2})
        self.st.disconnect_power_supply()
        self.assertFalse(self.port.writes)
        self.assertTrue(self.port.closed)
        self.backend.dispatch("app.configure", {"azBaudRate": 115200})
        self.assertFalse(self.backend.power_supply_resources)

    def test_scan_timeout_is_not_a_device(self):
        with (patch("tauri_bridge.device_discovery.list_tdk_serial_resources", return_value=["ASRL10::INSTR"]),
              patch.object(self.port, "read_bytes", side_effect=TimeoutError("VI_ERROR_TMO"))):
            self.backend.dispatch("device.refresh", {"device": "powerSupply"})
            worker = self.backend.power_supply_detect_thread
            if worker:
                self.assertTrue(worker.wait(3000))
        self.assertFalse(self.backend.power_supply_resources)
        self.assertIn("ASRL10::INSTR 无应答", self.backend.power_supply_detection_detail)
        self.assertFalse(self.port.writes)
        self.assertTrue(self.port.closed)

    def test_stop_during_preflight_blocks_increase(self):
        self.enable()
        with (patch.object(self.st.power_supply_controller, "_check_enable", side_effect=RuntimeError("停止")),
              self.assertRaisesRegex(RuntimeError, "停止")):
            self.st.set_current({"currentA": 2})
        self.assertNotIn((29, 2000), self.port.writes)
        self.st.safe_ramp_down()
        self.assertTrue(self.st.shutdown_confirmed)

    def test_live_output_at_connect_is_not_adopted(self):
        self.port.values.update({28: 1, 33: 1, 29: 5000})
        self.st.connect_power_supply()
        self.assertTrue(self.st.shutdown_requested)
        self.assertFalse(self.st.shutdown_confirmed)
        self.assertFalse(self.port.writes)
        self.st.safe_ramp_down()
        self.assertEqual(self.port.writes, [(33, 0), (29, 0)])

    def test_refuse_substitution_after_scan(self):
        self.scan()
        self.port.values[0x50] = b"TEST-002".ljust(16)
        with self.assertRaisesRegex(RuntimeError, "序列号"):
            self.st.connect_power_supply()
        self.assertTrue(self.port.closed)
        self.assertFalse(self.port.writes)

    def test_wrong_model_or_rating(self):
        for reg, value in [(0x60, b"AZ3000-150".ljust(16)), (0x3C, 20000), (0x50, b" " * 16)]:
            with self.subTest(reg=reg), patch.dict(self.port.values, {reg: value}), self.assertRaises(RuntimeError):
                self.st.connect_power_supply()
        self.assertFalse(self.port.writes)

    def test_reject_broadcast_and_invalid_config(self):
        for key, value in [("azAddress", 0), ("azAddress", 16), ("azAddress", 1.1),
                           ("rampDownStepA", 0.001), ("azBaudRate", 57600), ("azVoltageV", 250.001)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.st.configure({key: value})
        with self.assertRaises(ValueError):
            AzPowerSupply("ASRL10::INSTR", address=0)
        self.assertFalse(self.port.sent)

    def test_manual_and_protocol_examples(self):
        self.st.connect_power_supply()
        with self.assertRaises(ValueError):
            self.st.set_output({"enabled": True})
        self.assertFalse(self.port.writes)
        self.st.set_voltage({"voltageV": 10})
        self.st.set_output({"enabled": True})
        self.st.set_manual_current({"currentA": 10})
        self.assertEqual(self.port.writes, [(28, 1), (31, 10000), (29, 0), (33, 1), (29, 10000)])
        # V1.0 p.11 prints AB DF for the 10 V request. The p.7 algorithm and
        # independent CRC-16/MODBUS calculation both give A8 DF (low byte first).
        for frame in ["0103001c000145cc", "0110001c000102000165cc", "0110001f00020400002710a8df",
                      "0110002100010200016121", "0110001d000204000027102906"]:
            self.assertIn(bytes.fromhex(frame), self.port.sent)
        self.port.values[0x2E] = 9987
        self.assertEqual(self.st.power_supply_controller.read_output_current(), 9.987)
        self.port.values[0x2E] = 0
        self.st.set_output({"enabled": False})
        self.assertEqual(self.port.writes[-2:], [(33, 0), (29, 0)])
        self.assertTrue(self.st.shutdown_confirmed)

    def test_limits_and_automatic_voltage_gate(self):
        self.enable()
        self.assertEqual(self.port.values[31], 120123)
        for value in (12.001, -1, float("nan"), 0.0001):
            with self.assertRaises(ValueError):
                self.st.power_supply_controller.set_output_current(value)
        self.st.configure({"targetCurrentA": 1.001})
        with self.assertRaisesRegex(ValueError, "0.01"):
            self.st._automatic_settings()
        self.st.configure({"targetCurrentA": 12.001})
        with self.assertRaises(ValueError):
            self.st._automatic_settings()
        self.st.configure({"targetCurrentA": 12, "azVoltageV": 125})
        self.assertIn("az_voltage_unconfirmed", [b["code"] for b in self.st.automatic_readiness()["blockers"]])

    def test_enable_requires_matching_values_and_no_alarms(self):
        self.st.connect_power_supply()
        self.st.set_voltage({"voltageV": 250})
        for reg, value in [(0x37, 1), (0x1F, 10000), (0x1C, 0)]:
            with self.subTest(reg=reg), patch.dict(self.port.values, {reg: value}), self.assertRaises(RuntimeError):
                self.st.power_supply_controller.set_output_enabled(True)
        self.assertNotIn((33, 1), self.port.writes)

    def test_readback_failure_blocks_increases_and_requires_off(self):
        self.enable()
        self.port.ignore = 29
        with self.assertRaisesRegex(RuntimeError, "回读"):
            self.st.set_current({"currentA": 3})
        self.assertFalse(self.st.shutdown_confirmed)
        self.assertTrue(self.st.shutdown_requested)
        self.port.ignore = 33
        with self.assertRaises(RuntimeError):
            self.st.disconnect_power_supply()
        self.assertIsNone(self.st.power_supply_controller.output_enabled)
        self.assertFalse(self.port.closed)
        self.port.ignore = None
        self.st.disconnect_power_supply()
        self.assertTrue(self.port.closed)

    def test_bad_crc_or_echo_never_replays_writes(self):
        self.st.connect_power_supply()
        self.port.values[28] = 1
        self.port.corrupt = lambda f: rtu_frame(f[:3] + b"\x22" + f[4:-2]) if f[1] == 16 else f
        with self.assertRaisesRegex(RuntimeError, "回显"):
            self.st.set_voltage({"voltageV": 10})
        self.assertEqual(self.port.writes, [(31, 10000)])
        self.port.corrupt = lambda f: f[:-1] + bytes([f[-1] ^ 1])
        with self.assertRaisesRegex(RuntimeError, "CRC"):
            self.st.power_supply_controller.read_output_voltage()

    def test_automatic_and_shutdown(self):
        self.enable()
        st = self.st
        st.power_meter_reader = MagicMock(is_ready=True)
        reading = PowerMeterReading(elapsed_s=5, power_w=4, stable=True, stable_span_w=0.02,
                                    stable_window_s=3, stable_median_w=4, stability_generation=1)
        with (patch.object(st, "_wait_for_automatic_acquisition"),
              patch.object(st, "_wait_for_automatic_stability", return_value=(reading, None, 1, 0)),
              patch.object(st, "_wait_for_automatic_stable_hold", return_value=(reading, None))):
            st.start_automatic({"sn": "AZ-AUTO", "outputDir": str(self.directory),
                                "initialCurrentA": 2, "currentStepA": 2, "targetCurrentA": 6})
            st._automatic_thread.join(10)
            self.assertFalse(st._automatic_thread.is_alive(), st.automatic_detail)
        self.assertEqual(st.automatic_terminal_outcome, "succeeded", st.automatic_detail)
        self.assertEqual([(row.current_a, row.voltage_v) for row in st.record_store.snapshot()],
                         [(2, 64.312), (4, 64.312), (6, 64.312)])
        self.assertEqual([v for r, v in self.port.writes if r == 29],
                         [*range(0, 6001, 500), *range(5500, -1, -500)])
        self.assertTrue(st.shutdown_confirmed)
        self.assertEqual(self.port.values[33], 0)
