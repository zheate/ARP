"""All meters/currents share relative 2-sigma and fitted drift limits."""
import itertools
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from combined_test.core import PowerStabilityDetector
from combined_test.devices import PowerMeterReaderThread
from combined_test.models import PowerMeterSettings, PowerMeterReading
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings

DRIVERS = ("caihuang", "coherent", "laserpoint", "ophir", "gentec", "fieldbest")

class UnifiedPowerStabilityTests(unittest.TestCase):
    def test_reader_preserves_raw_samples_and_redetects_step_after_reconnecting(self):
        import tools.power_meter_mvp as drivers

        raw_values = [31.2, 31.3] * 55 + [31.2]
        meter = MagicMock()
        meter.test.return_value = "OK"
        before_disconnect = [31.2] * 3
        meter.read_power_w.side_effect = before_disconnect + [drivers.pyvisa.errors.VisaIOError(-1073807360)] + raw_values
        reader = PowerMeterReaderThread(PowerMeterSettings("ASRL1::INSTR", 974, 1.04, 100, 5, 0.2, driver_kind="laserpoint", absolute_floor_w=0.2))
        readings, failures = [], []
        point_generation = reader.reset_stability_window()

        def receive(reading):
            readings.append(reading)
            if len(readings) == len(before_disconnect) + len(raw_values):
                reader.stop()

        reader.reading.connect(receive)
        reader.failed.connect(failures.append)
        ticks = itertools.count(0, 0.05)
        with patch.object(drivers, "LaserPointPowerMeter", return_value=meter), patch("combined_test.devices.time", SimpleNamespace(monotonic=lambda: next(ticks))), patch.object(reader._stop_requested, "wait", return_value=False):
            reader.run()
        self.assertEqual(failures, [])
        self.assertEqual([reading.power_w for reading in readings], [value * 1.04 for value in before_disconnect + raw_values])
        self.assertEqual({r.stability_generation for r in readings}, {point_generation})
        self.assertEqual([r.connection_generation for r in readings],
                         [0] * len(before_disconnect) + [1] * len(raw_values))
        self.assertFalse(readings[len(before_disconnect)].stable)
        self.assertEqual(readings[len(before_disconnect)].stable_window_s, 0)
        self.assertTrue(readings[-1].stable)
        self.assertGreater(readings[-1].stability_percent, 0.2)
        self.assertGreater(readings[-1].stability_limit_w, readings[-1].stability_drift_limit_w)
        self.assertFalse(readings[-1].stability_drift_exceeded)
        self.assertTrue(math.isfinite(readings[-1].stability_drift_w))
        self.assertEqual(meter.close.call_count, 2)

class UnifiedPowerRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.backend = HeadlessBackend(JsonSettings(Path(self.directory.name) / "settings.json"))
        self.station = self.backend.runtime

    def tearDown(self):
        self.backend.export_worker.graceful_stop(timeout_s=2)
        self.directory.cleanup()

    def test_all_brands_start_with_the_same_parameters_and_no_legacy_floor(self):
        for driver in DRIVERS:
            with self.subTest(driver=driver):
                self.station.power_meter_reader = None
                self.station.configuration.update(powerMeterDriverKind=driver, powerMeterResource="TEST")
                with patch.object(self.backend.power_meter_profiles, "require_ready"), patch("tauri_bridge.station_runtime.PowerMeterReaderThread") as factory:
                    self.station.start_power_meter()
                settings = factory.call_args.args[0]
                self.assertEqual(settings.absolute_floor_w, 0)
                self.assertEqual(settings.stability_limit_percent, 0.2)
        self.station.power_meter_reader = None
        self.backend.dispatch("app.configure", {"powerStabilityAbsoluteFloorW": 100})
        self.assertNotIn("powerStabilityAbsoluteFloorW", self.station.configuration)

    def test_same_trace_produces_identical_results_at_every_brand_and_current(self):
        from tauri_bridge.station_automatic import automatic_power_stability_window_s, automatic_power_stability_span_limit_w
        traces = (
            [32.5 + (i % 2) * 0.01 for i in range(101)],
            [32.5 + i * 0.002 for i in range(101)],
            [32.5 - i * 0.002 for i in range(101)],
        )
        baseline = None
        for driver in DRIVERS:
            for current in (0.1, 0.6, 2, 2.01, 20):
                with self.subTest(driver=driver, current=current):
                    self.assertIsNone(automatic_power_stability_span_limit_w(current, driver))
                    window = automatic_power_stability_window_s("standard", 3, current)
                    self.assertEqual(window, 8)
                    results = []
                    for trace in traces:
                        detector = PowerStabilityDetector()
                        for i, value in enumerate(trace):
                            result = detector.add_sample(i / 10, value)
                        results.append(result)
                    if baseline is None:
                        baseline = results
                    else:
                        self.assertEqual(results, baseline)

    def test_snapshot_uses_the_same_criterion_and_raw_liv_median(self):
        station = self.station
        reading = PowerMeterReading(5, 32.552, True, 0.104, 5, 32.448)
        station._on_power_reading(reading)
        self.assertIs(station.latest_power, reading)
        self.assertEqual(station.power_points[-1]["powerW"], 32.552)
        self.assertEqual(station._stable_power_w(reading), 32.448)
        for driver in DRIVERS:
            station.configuration["powerMeterDriverKind"] = driver
            snapshot = self.backend.snapshot()["automaticTest"]["stability"]
            self.assertEqual(set(snapshot), {"elapsedS", "requiredS", "holdElapsedS", "holdRequiredS",
                "powerStable", "quality", "hasReading", "wavelengthRequired", "wavelengthStable"})
            self.backend.dispatch("app.configure", {"stabilityLimitPercent": 99, "powerStabilityAbsoluteFloorW": 99})
            self.assertNotIn("stabilityLimitPercent", station.configuration)
            meter = self.backend.snapshot()["devices"]["powerMeter"]
            self.assertNotIn("stabilityPercent", meter)
            self.assertNotIn("stabilityLimitPercent", meter)
