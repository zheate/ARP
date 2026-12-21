from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from openpyxl import load_workbook
from pyvisa import constants
from pyvisa.errors import VisaIOError

from combined_test.devices import PowerMeterReaderThread
from combined_test.excel_export import ExcelTestRecord, save_test_records
from combined_test.models import PowerMeterOption, PowerMeterSettings
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tools import power_meter_mvp as meters


RESOURCE = "ASRL7::INSTR"


class FieldBestSerial:
    """Simulate a byte stream without assuming a line terminator."""

    def __init__(self):
        self.speed = 9600
        self.replies = {"?ST%": b"6", "?cala%": b"cala=1.123\r\n", "?pw%": b"123.4567"}
        self.commands = []
        self.buffer = bytearray()
        self.closes = 0

    def flush(self, _mask):
        self.buffer.clear()

    def write(self, command):
        if self.write_termination or self.buffer or command not in self.replies:
            raise AssertionError(f"Unexpected command or framing: {command}")
        self.commands.append((self.baud_rate, command))
        if self.baud_rate == self.speed:
            self.buffer.extend(self.replies[command])

    @property
    def bytes_in_buffer(self):
        return min(len(self.buffer), 2)

    def read_bytes(self, count):
        if len(self.buffer) < count:
            raise VisaIOError(constants.StatusCode.error_timeout)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def close(self):
        self.closes += 1


class FieldBestTests(unittest.TestCase):
    def setUp(self):
        self.inst = FieldBestSerial()
        self.manager = Mock()
        self.manager.open_resource.return_value = self.inst
        self.enterContext(patch.object(meters, "acquire_visa_resource_manager", return_value=self.manager))
        self.release = self.enterContext(patch.object(meters, "release_visa_resource_manager"))

    def test_identification_uses_tagged_reply_and_falls_back_to_second_baud(self):
        self.inst.speed = 115200
        result = meters.FieldBestPowerMeter.probe("COM7")
        self.assertEqual(result.resource, RESOURCE)
        self.assertEqual(result.driver_kind, "fieldbest")
        self.assertEqual(result.serial_number, "")
        self.assertIn("mW", result.detail)
        self.assertEqual(self.inst.commands, [(9600, "?ST%"), (115200, "?ST%"), (115200, "?cala%")])
        self.assertEqual((self.inst.data_bits, self.inst.parity, self.inst.stop_bits),
                         (8, constants.Parity.none, constants.StopBits.one))
        self.assertEqual(self.inst.closes, 1)
        self.release.assert_called_once_with(self.manager)

    def test_unrelated_serial_data_and_timeout_do_not_identify(self):
        for sensor, coefficient in [(b"", b""), (b"0", b"0"), (b"OK", b"cala=1.000"),
                                    (b"2", b"cala=ERR"), (b"6\r\n2", b"cala=1.000")]:
            with self.subTest(sensor=sensor, coefficient=coefficient):
                self.inst.replies.update({"?ST%": sensor, "?cala%": coefficient})
                self.assertIsNone(meters.FieldBestPowerMeter.probe(RESOURCE))
        self.assertEqual(self.inst.closes, 5)
        self.assertEqual(self.release.call_count, 5)

    def test_sensor_units_and_vendor_limits_are_applied_before_conversion(self):
        for sensor, value, expected in [
            (b"0", b"-100", -0.1), (b"1\r\n", b"+0.125mW", 0.000125),
            (b"6%", b"9999%", 9.999), (b"2", b" -1.5e-3 W\r\n", -0.0015),
            (b"5", b"234.56789", 234.56789), (b"7", b"0", 0.0),
            (b"2", b"3.14\x007", 3.14),
        ]:
            self.inst.replies.update({"?ST%": sensor, "?pw%": value})
            with self.subTest(sensor=sensor), closing(meters.FieldBestPowerMeter(RESOURCE)) as meter:
                self.assertEqual(meter.test(), "OK")
                self.assertEqual(meter.read_power_w(), expected)

    def test_power_reply_with_one_digit_after_nul(self):
        self.inst.replies.update({"?ST%": b"1", "?pw%": b"0.00\x005"})
        with closing(meters.FieldBestPowerMeter(RESOURCE)) as meter:
            self.assertEqual(meter.test(), "OK")
            self.assertEqual(meter.read_power_w(), 0.0)
            self.inst.replies["?pw%"] = b"1.25\x009\r\n"
            self.assertEqual(meter.read_power_w(), 1.25 / 1000)
            self.inst.replies["?pw%"] = b"0.005"
            self.assertEqual(meter.read_power_w(), 0.005 / 1000)

    def test_changed_sensor_and_invalid_readings_do_not_replay_last_value(self):
        with closing(meters.FieldBestPowerMeter(RESOURCE)) as meter:
            meter.test()
            for data in [b"1 W", b"10.0 mV", b"NaN", b"-100.01", b"10000", b"1e500",
                         b"1\r\n2", b"3.4 ERR", b"\xff",
                         b"1.00\x00ERR", b"1.00\x00W", b"1.00\x002.00", b"1.00\x0012",
                         b"1.\x005", b"1.00 W\x005", b"10000.00\x005"]:
                with self.subTest(data=data), self.assertRaises(RuntimeError):
                    self.inst.replies["?pw%"] = data
                    meter.read_power_w()
            # The length guard aborts before draining the last bytes.
            self.inst.replies["?pw%"] = b"1" * 65
            with self.assertRaisesRegex(RuntimeError, "响应过长"):
                meter.read_power_w()
            self.inst.buffer.clear()
            self.inst.replies["?ST%"] = b"2"
            with self.assertRaisesRegex(RuntimeError, "探头类型"):
                meter.read_power_w()
            self.assertEqual(self.inst.commands[-1][1], "?ST%")

    def test_diagnostic_reads_full_precision_without_writing_wavelength(self):
        output = io.StringIO()
        with redirect_stdout(output):
            meters.main(["--driver", "fieldbest", "--resource", "COM7", "--samples", "1"])
        self.assertEqual(json.loads(output.getvalue())["power_w"], 123.4567 / 1000)
        self.assertEqual(self.inst.closes, 1)

    def test_disconnect_stops_without_reopening_an_unverifiable_probe(self):
        reader = PowerMeterReaderThread(PowerMeterSettings(
            resource=RESOURCE, wavelength_nm=976.0, interval_ms=50, software_gain=1.0,
            stable_window_s=3.0, stability_limit_percent=0.2, driver_kind="fieldbest",
        ))
        readings, failures = [], []
        reader.failed.connect(failures.append)

        def disconnect(reading):
            readings.append(reading.power_w)
            self.inst.write = Mock(side_effect=VisaIOError(constants.StatusCode.error_system_error))

        reader.reading.connect(disconnect)
        reader.run()
        self.assertEqual(readings, [123.4567 / 1000])
        self.assertEqual(len(failures), 1)
        self.assertFalse(reader.is_ready)
        self.manager.open_resource.assert_called_once_with(RESOURCE)
        self.assertEqual(self.inst.closes, 1)

    def _station(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.backend = HeadlessBackend(JsonSettings(Path(self.directory) / "settings.json"))
        self.addCleanup(self.backend.export_worker.graceful_stop, timeout_s=5.0)
        self.addCleanup(self.backend.runtime.stop_power_meter)
        for driver in (meters.CaihuangPowerMeter, meters.CoherentPowerMeter,
                       meters.LaserPointPowerMeter, meters.GentecPowerMeter):
            self.enterContext(patch.object(driver, "probe", return_value=None))
        self.enterContext(patch.object(meters.OphirPowerMeter, "probe_all", return_value=[]))
        self.enterContext(patch("combined_test.devices._list_power_meter_serial_resources", return_value=[RESOURCE]))
        self.backend.dispatch("device.refresh", {"device": "powerMeter"})
        worker = self.backend.power_meter_detect_thread
        if worker:
            self.assertTrue(worker.wait(3000))
        self.assertEqual(self.backend.runtime.configuration["powerMeterDriverKind"], "fieldbest")
        return self.backend.runtime

    def _read(self, method, params):
        st = self.backend.runtime
        received = threading.Event()
        accept = st._on_power_reading

        def capture(reading):
            accept(reading)
            received.set()

        with patch.object(st, "_on_power_reading", side_effect=capture):
            try:
                self.backend.dispatch(method, params)
                self.assertTrue(received.wait(3), st.power_meter_error)
                self.assertEqual(st.latest_power.raw_power_w, 123.4567 / 1000)
                self.assertEqual(st.latest_power.power_w, st.latest_power.raw_power_w)
                return st.latest_power.power_w
            finally:
                st.stop_power_meter()

    def test_port_only_restore_manual_read_zero_guard_and_workbook(self):
        st = self._station()
        self.assertEqual(st.configuration["powerMeterSerialNumber"], "")
        self.assertEqual(st.configuration["softwareGain"], 1.0)
        self.assertIsNone(self.backend.power_meter_profiles.library())
        with patch.object(self.backend.discovery, "_refresh_spectrometer"):
            self.backend.discovery.start_remembered_device_discovery()
        self.assertIn("FieldBest", self.backend.snapshot()["devices"]["powerMeter"]["resources"][0])
        with self.assertRaisesRegex(RuntimeError, "FieldBest"):
            self.backend.dispatch("powerMeter.setRelativeZero", {"enabled": True})
        self.manager.open_resource.assert_called_once_with(RESOURCE)
        power = self._read("powerMeter.start", {})
        st.configuration.update(sn="FB", outputDir=self.directory)
        st._ensure_manual_recording_session()
        session = st.record_store.current_session
        st._ensure_manual_recording_session()
        self.assertIs(st.record_store.current_session, session)
        record = ExcelTestRecord(1, 2, power, power / 2, 976, 976, 0.5, 0.9, [976], [1])
        target = save_test_records(session.workbook_path, [record], session=session)
        with closing(load_workbook(target, read_only=True, data_only=True)) as book:
            rows = dict(book["会话信息"].iter_rows(max_col=2, values_only=True))
            self.assertEqual(rows["功率计驱动"], "fieldbest")
            self.assertFalse(rows["功率计校准波长 (nm)"])
            self.assertFalse(rows["powerMeterWavelengthNm"])
            self.assertFalse(rows["功率计探头 SN"])

    def test_switch_drops_previous_gain_and_noise_without_creating_a_fake_serial(self):
        st = self._station()
        fieldbest = self.backend.power_meter_options[0]
        original = PowerMeterOption(RESOURCE, "LaserPoint", "test", "laserpoint", "123456")
        self.backend.discovery._bind_power_meter_option(st, original)
        st.configuration["softwareGain"] = 1.15
        st.power_stability.model = SimpleNamespace(identity="123456", recurrent_jump_w=0.01)
        self.backend.discovery._bind_power_meter_option(st, fieldbest)
        self.assertEqual(st.configuration["softwareGain"], 1.0)
        self.assertEqual(st.power_stability.noise_jump_w(), 0.0)
        self.assertIsNone(st.power_stability.session_metadata()["background"])
        self.assertNotIn("fieldbest:", self.backend.device_profiles["powerMeters"])

    def test_automatic_start_reads_watts_without_claiming_a_wavelength(self):
        st = self._station()
        supply = SimpleNamespace(is_connected=True, output_enabled=True)
        with patch.object(st, "connect_power_supply", side_effect=lambda: setattr(st, "power_supply_controller", supply)):
            self.backend.dispatch("powerSupply.connect", {"workflow": "automatic"})
        with patch.object(st, "_run_automatic"):
            self._read("automatic.start", {"sn": "FB", "outputDir": self.directory})
        self.assertFalse(st.record_store.current_session.settings["powerMeterWavelengthNm"])

    def test_invalid_initial_measurement_fails_before_ready(self):
        st = self._station()
        self.inst.replies["?pw%"] = b"OVER"
        failed = threading.Event()
        with patch.object(st, "_on_power_failed", side_effect=lambda message: failed.set()), \
                patch.object(st, "_on_power_ready") as ready:
            self.backend.dispatch("powerMeter.start", {})
            self.assertTrue(failed.wait(3))
            st.stop_power_meter()
            ready.assert_not_called()
        self.assertIsNone(st.latest_power)
        self.assertEqual(self.inst.closes, 2)
