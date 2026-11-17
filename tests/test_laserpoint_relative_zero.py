"""Offline coverage of reversible LaserPoint zeroing; VISA is always replaced."""

import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from combined_test.devices import PowerMeterReaderThread
from combined_test.automation import AutomaticTestState
from combined_test.models import PowerMeterSettings
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tools import power_meter_mvp


class LaserPointInstrument:
    def __init__(self):
        self.power = 0.25
        self.serial = "222483"
        self.failure = None
        self.writes = []
        self.queries = []
        self.closed = False
        self.reply = ""

    @property
    def bytes_in_buffer(self):
        return len(self.reply)

    def write(self, command):
        self.writes.append(command)
        self.reply = "#ok;"

    def read(self):
        reply, self.reply = self.reply, ""
        return reply

    def query(self, command):
        self.queries.append(command)
        if self.failure:
            raise self.failure
        return {
            "*SERNU": f"#S{self.serial};", "*X1D": "#0;",
            "*OUTPM": f"#{self.power};", "*FSWX1 0": "#3000_W;",
        }[command]

    def close(self):
        self.closed = True


class LaserPointRelativeZeroTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.backend = HeadlessBackend(JsonSettings(Path(self.directory.name) / "settings.json"))
        self.station = self.backend.runtime
        self.station.configuration.update(
            powerMeterResource="ASRL6::INSTR", powerMeterDriverKind="laserpoint",
            powerMeterSerialNumber="222483", powerMeterWavelengthNm=974.0,
            softwareGain=1.04, sn="TEST", outputDir=self.directory.name,
        )
        self.instrument = LaserPointInstrument()
        self.acquire = self.enterContext(patch.object(power_meter_mvp, "acquire_visa_resource_manager"))
        self.acquire.return_value.open_resource.return_value = self.instrument
        self.enterContext(patch.object(power_meter_mvp, "release_visa_resource_manager"))

    def tearDown(self):
        self.backend.export_worker.graceful_stop(timeout_s=5.0)
        self.directory.cleanup()

    def toggle(self, enabled):
        return self.backend.dispatch("powerMeter.setRelativeZero", {"enabled": enabled})

    def state(self):
        return self.backend.snapshot()["devices"]["powerMeter"]["relativeZero"]

    def test_capture_uses_device_watts_and_cancel_never_opens_visa(self):
        self.toggle(True)
        self.assertEqual(self.state()["offsetW"], 0.25)
        self.assertTrue(self.state()["enabled"])
        self.assertTrue(self.instrument.closed)
        self.assertEqual(self.instrument.writes, ["*POWER", "*SETX1 3", "*SETLAM00974"])
        self.acquire.reset_mock()
        self.toggle(False)
        self.assertFalse(self.state()["enabled"])
        self.assertEqual(self.state()["offsetW"], 0.0)
        self.acquire.assert_not_called()

    def test_repeated_zero_replaces_baseline_with_new_unadjusted_reading(self):
        self.toggle(True)
        self.instrument.power = -0.125
        self.toggle(True)
        self.assertEqual(self.state()["offsetW"], -0.125)

    def test_zero_baseline_still_counts_as_enabled(self):
        self.instrument.power = 0.0
        self.toggle(True)
        self.assertTrue(self.state()["enabled"])

    def test_baseline_is_bound_to_probe_wavelength_and_driver_but_not_port_or_gain(self):
        self.toggle(True)
        for key, value in (("powerMeterSerialNumber", "OTHER"), ("powerMeterWavelengthNm", 976), ("powerMeterDriverKind", "caihuang")):
            previous = self.station.configuration[key]
            self.station.configuration[key] = value
            self.assertFalse(self.state()["enabled"], key)
            self.station.configuration[key] = previous
        self.station.configuration.update(powerMeterResource="ASRL8::INSTR", softwareGain=2)
        self.assertEqual(self.state()["offsetW"], 0.25)

    def test_wrong_probe_or_failed_read_preserves_previous_baseline_and_closes(self):
        self.toggle(True)
        for failure, serial, power in ((None, "999999", 1), (TimeoutError("offline timeout"), "222483", 1), (None, "222483", math.nan)):
            self.instrument.failure, self.instrument.serial, self.instrument.power = failure, serial, power
            self.instrument.closed = False
            with self.assertRaises((RuntimeError, TimeoutError)):
                self.toggle(True)
            self.assertTrue(self.instrument.closed)
            self.assertEqual(self.state()["offsetW"], 0.25)

    def test_running_or_unsaved_points_block_both_actions_before_visa(self):
        self.station.power_meter_reader = object()
        for enabled in (True, False):
            with self.assertRaisesRegex(RuntimeError, "停止功率采集"):
                self.toggle(enabled)
        self.station.power_meter_reader = None
        with patch.object(self.station.record_store, "unsaved_records", return_value=[object()]):
            for enabled in (True, False):
                with self.assertRaisesRegex(ValueError, "保存"):
                    self.toggle(enabled)
        self.acquire.assert_not_called()

    def test_missing_probe_identity_blocks_capture(self):
        self.station.configuration["powerMeterSerialNumber"] = ""
        with self.assertRaisesRegex(ValueError, "识别"):
            self.toggle(True)
        self.acquire.assert_not_called()

    def test_automatic_workflow_blocks_both_actions(self):
        self.station.automatic.state = AutomaticTestState.PAUSED
        for enabled in (True, False):
            with self.assertRaisesRegex(RuntimeError, "自动测试"):
                self.toggle(enabled)
        self.acquire.assert_not_called()

    def test_automatic_session_freezes_baseline(self):
        self.toggle(True)
        frozen = self.state()
        self.station._begin_recording_session(self.station.automatic.settings)
        self.assertEqual(self.station.record_store.current_session.settings["powerMeterRelativeZero"], frozen)
        self.toggle(False)
        self.assertEqual(self.station.record_store.current_session.settings["powerMeterRelativeZero"], frozen)

    def test_new_runtime_does_not_restore_software_baseline(self):
        self.toggle(True)
        restarted = HeadlessBackend(JsonSettings(Path(self.directory.name) / "restart.json"))
        try:
            restarted.runtime.configuration.update(self.station.configuration)
            self.assertFalse(restarted.snapshot()["devices"]["powerMeter"]["relativeZero"]["enabled"])
        finally:
            restarted.export_worker.graceful_stop(timeout_s=5.0)

    def test_start_and_session_metadata_share_the_same_offset(self):
        self.toggle(True)
        self.station._ensure_manual_recording_session()
        self.assertEqual(self.station.record_store.current_session.settings["powerMeterRelativeZero"], self.state())
        with patch.object(self.backend.power_meter_profiles, "require_ready"), patch("tauri_bridge.station_runtime.PowerMeterReaderThread") as reader:
            self.station.start_power_meter()
        self.assertEqual(reader.call_args.args[0].relative_zero_offset_w, 0.25)
        self.station.power_meter_reader = None

    def test_acquisition_subtracts_before_gain_and_preserves_raw_power(self):
        self.instrument.power = 0.125
        reader = PowerMeterReaderThread(PowerMeterSettings(
            resource="ASRL6::INSTR", wavelength_nm=974, software_gain=1.04,
            interval_ms=0, stable_window_s=5, stability_limit_percent=0.2,
            driver_kind="laserpoint", serial_number="222483", relative_zero_offset_w=0.25,
        ))
        readings, failures = [], []
        reader.failed.connect(failures.append)
        reader.reading.connect(lambda reading: (readings.append(reading), reader.stop()))
        reader.run()
        self.assertEqual(failures, [])
        self.assertEqual(len(readings), 1)
        self.assertAlmostEqual(readings[0].power_w, -0.13, places=14)
        self.assertEqual(readings[0].raw_power_w, 0.125)
        self.assertEqual(readings[0].relative_zero_offset_w, 0.25)
        self.assertNotIn("*ZERO", self.instrument.writes)

    def test_cancel_restores_subsequent_acquisition_without_changing_gain(self):
        self.toggle(True)
        self.instrument.power = 1.5
        for enabled, expected in ((True, 1.3), (False, 1.56)):
            if not enabled:
                self.toggle(False)
            with patch.object(self.backend.power_meter_profiles, "require_ready"), patch("tauri_bridge.station_runtime.PowerMeterReaderThread") as factory:
                self.station.start_power_meter()
            settings = replace(factory.call_args.args[0], interval_ms=0)
            self.station.power_meter_reader = None
            reader = PowerMeterReaderThread(settings)
            readings, failures = [], []
            reader.reading.connect(lambda reading: (readings.append(reading), reader.stop()))
            reader.failed.connect(failures.append)
            reader.run()
            self.assertEqual(failures, [])
            self.assertAlmostEqual(readings[0].power_w, expected, places=14)
            self.assertEqual(readings[0].raw_power_w, 1.5)

    def test_same_probe_reconnect_preserves_offset_and_raw_reading(self):
        self.toggle(True)
        replacement = LaserPointInstrument()
        replacement.power = 1.5
        self.instrument.failure = power_meter_mvp.pyvisa.errors.VisaIOError(-1073807360)
        self.acquire.return_value.open_resource.side_effect = [self.instrument, replacement]
        reader = PowerMeterReaderThread(PowerMeterSettings(
            resource="ASRL6::INSTR", wavelength_nm=974, software_gain=1.04,
            interval_ms=0, stable_window_s=5, stability_limit_percent=0.2,
            driver_kind="laserpoint", serial_number="222483", relative_zero_offset_w=0.25,
        ))
        # Fail the first read after a successful identity/configuration check.
        original_query = self.instrument.query
        def query(command):
            if command == "*X1D":
                raise self.instrument.failure
            failure, self.instrument.failure = self.instrument.failure, None
            try:
                return original_query(command)
            finally:
                self.instrument.failure = failure
        self.instrument.query = query
        readings, failures = [], []
        reader.reading.connect(lambda reading: (readings.append(reading), reader.stop()))
        reader.failed.connect(failures.append)
        reader.run()
        self.assertEqual(failures, [])
        self.assertAlmostEqual(readings[0].power_w, 1.3, places=14)
        self.assertEqual(readings[0].raw_power_w, 1.5)
        self.assertEqual(readings[0].connection_generation, 1)
        self.assertTrue(self.instrument.closed)
        self.assertTrue(replacement.closed)


if __name__ == "__main__":
    unittest.main()
