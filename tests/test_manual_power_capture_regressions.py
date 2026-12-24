from __future__ import annotations

import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from combined_test.models import PowerMeterReading
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings


class ManualPowerCaptureRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.backend = HeadlessBackend(JsonSettings(Path(self.directory.name) / "settings.json"))
        self.station = self.backend.runtime
        self.station.configuration.update({"sn": "MANUAL-REGRESSION", "outputDir": self.directory.name})
        self.station.power_supply_controller = SimpleNamespace(
            read_output_voltage=Mock(return_value=10.0), is_connected=True,
        )
        self.station.power_meter_reader = self._reader()
        self.station.active_current_a = 1.0
        self.station.latest_power = self._reading(1)
        self.station.latest_power_received_monotonic_s = time.monotonic()
        self.station.recorded_manual_stable_current_a = 1.0
        self.station.recorded_manual_stability_generation = 1
        self.station._record_manual_voltage_point(10.0)
        self.saved_records = self.station.record_store.snapshot()
        self.assertEqual(len(self.saved_records), 1)

    def tearDown(self) -> None:
        self.backend.export_worker.graceful_stop()
        self.directory.cleanup()

    @staticmethod
    def _reader():
        return SimpleNamespace(
            is_ready=True, stop=Mock(), wait=Mock(return_value=True),
            reset_stability_window=Mock(return_value=3),
        )

    @staticmethod
    def _reading(generation):
        return PowerMeterReading(
            elapsed_s=5.0, power_w=4.0, stable=True, stable_span_w=0.02,
            stable_window_s=3.0, stable_median_w=4.0, stability_generation=generation,
        )

    def _arm_delayed_capture(self, current_a=2.0, power_w=4.0):
        station = self.station
        station.power_meter_reader = self._reader()
        station.active_current_a = current_a
        station.pending_manual_stable_current_a = current_a
        station.pending_manual_stability_generation = 2
        with patch("tauri_bridge.station_runtime.threading.Thread") as timer:
            station._on_power_reading(replace(self._reading(2), power_w=power_w, stable_median_w=power_w))
        self.assertEqual(station.recorded_manual_stable_current_a, current_a)
        return timer.call_args.kwargs["target"]

    def test_instability_revokes_tentative_chart_power_and_restarts_capture(self):
        station = self.station
        for current_a in (2.0, 1.0):
            with self.subTest(current=current_a):
                existing_points = dict(station.stable_power_points)
                callback = self._arm_delayed_capture(current_a, 5.0)
                self.assertEqual(station.stable_power_points[current_a], 5.0)
                revision = station.series_revisions["stable"]
                station._on_power_reading(replace(self._reading(2), elapsed_s=5.1, stable=False))
                with patch("tauri_bridge.station_runtime.time.sleep"):
                    callback()

                self.assertEqual(station.stable_power_points, existing_points)
                self.assertEqual(station.series_revisions["stable"], revision + 1)
                self.assertEqual(station.manual_capture["state"], "waiting_stable")
                self.assertEqual(station.pending_manual_stability_generation, 3)
                self.assertEqual(station.record_store.snapshot(), self.saved_records)
                station.power_supply_controller.read_output_voltage.assert_not_called()

    def test_invalidation_preserves_committed_replacement(self):
        self._arm_delayed_capture(1.0, 5.0)
        station = self.station
        station._record_manual_voltage_point(10.0)
        self.assertEqual(station.manual_capture["state"], "recorded")
        revision = station.series_revisions["stable"]
        station._on_power_reading(replace(self._reading(2), elapsed_s=5.1, stable=False))
        station._invalidate_manual_power_capture()
        self.assertEqual(station.stable_power_points, {1.0: 5.0})
        self.assertEqual(station.series_revisions["stable"], revision)

    def test_invalidation_restores_earlier_power_at_the_same_current(self):
        self._arm_delayed_capture(1.0, 5.0)
        station = self.station
        revision = station.series_revisions["stable"]
        station._invalidate_manual_power_capture()
        self.assertEqual(station.stable_power_points, {1.0: 4.0})
        self.assertEqual(station.series_revisions["stable"], revision + 1)
        self.assertEqual(station.record_store.snapshot(), self.saved_records)

    def test_in_flight_voltage_from_cancelled_capture_cannot_record_its_replacement(self):
        callback = self._arm_delayed_capture()
        station = self.station

        def requalify_during_voltage_read():
            station._on_power_reading(replace(self._reading(2), elapsed_s=5.1, stable=False))
            with patch("tauri_bridge.station_runtime.threading.Thread"):
                station._on_power_reading(replace(self._reading(3), elapsed_s=10.2))
            return 10.0

        station.power_supply_controller.read_output_voltage.side_effect = requalify_during_voltage_read
        with patch("tauri_bridge.station_runtime.time.sleep"):
            callback()

        self.assertEqual(station.record_store.snapshot(), self.saved_records)
        self.assertEqual(station.manual_capture["state"], "waiting_voltage")
        self.assertEqual(station.recorded_manual_stability_generation, 3)

    def test_failure_finish_and_stop_cancel_pending_timer_but_preserve_sample_and_records(self):
        station = self.station
        for stop_kind in ("failed", "finished", "stop"):
            with self.subTest(stop=stop_kind):
                callback = self._arm_delayed_capture()
                sample = station.latest_power
                sampled_at = station.latest_power_received_monotonic_s
                timer_generation = station._manual_voltage_timer_generation
                revision = station.series_revisions["stable"]
                if stop_kind == "failed":
                    station._on_power_failed("Ophir read timeout")
                elif stop_kind == "finished":
                    station._on_power_finished()
                else:
                    station.stop_power_meter()
                with patch("tauri_bridge.station_runtime.time.sleep"):
                    callback()
                station._record_manual_voltage_point(10.0)

                self.assertGreater(station._manual_voltage_timer_generation, timer_generation)
                self.assertIsNone(station.pending_manual_stable_current_a)
                self.assertIsNone(station.pending_manual_stability_generation)
                self.assertIsNone(station.recorded_manual_stable_current_a)
                self.assertIsNone(station.recorded_manual_stability_generation)
                self.assertIs(station.latest_power, sample)
                self.assertEqual(station.latest_power_received_monotonic_s, sampled_at)
                self.assertEqual(station.record_store.snapshot(), self.saved_records)
                self.assertIn(1.0, station.efficiency_points)
                self.assertEqual(station.stable_power_points, {1.0: 4.0})
                self.assertEqual(station.series_revisions["stable"], revision + 1)
                station.power_supply_controller.read_output_voltage.assert_not_called()

    def test_failure_during_voltage_read_prevents_late_record(self):
        callback = self._arm_delayed_capture()

        def fail_power_while_reading_voltage():
            self.station._on_power_failed("power stream stopped during voltage read")
            return 10.0

        self.station.power_supply_controller.read_output_voltage.side_effect = fail_power_while_reading_voltage
        with patch("tauri_bridge.station_runtime.time.sleep"):
            callback()
        self.station.power_supply_controller.read_output_voltage.assert_called_once()
        self.assertEqual(self.station.record_store.snapshot(), self.saved_records)

    def test_stale_or_stopped_reader_cannot_record_and_new_stable_capture_recovers(self):
        self._arm_delayed_capture()
        station = self.station
        station.latest_power_received_monotonic_s = time.monotonic() - 10.0
        station._record_manual_voltage_point(10.0)
        self.assertEqual(station.record_store.snapshot(), self.saved_records)
        station.latest_power_received_monotonic_s = time.monotonic()
        station.power_meter_reader.is_ready = False
        station._record_manual_voltage_point(10.0)
        self.assertEqual(station.record_store.snapshot(), self.saved_records)

        station._on_power_finished()
        callback = self._arm_delayed_capture()
        with patch("tauri_bridge.station_runtime.time.sleep"):
            callback()
        self.assertEqual(len(station.record_store.snapshot()), 1)
        station._on_power_reading(replace(self._reading(2), elapsed_s=5.1, transaction_started_monotonic_s=time.monotonic()))
        self.assertEqual(len(station.record_store.snapshot()), 2)
        self.assertAlmostEqual(station.efficiency_points[2.0], 20.0)


if __name__ == "__main__":
    unittest.main()
