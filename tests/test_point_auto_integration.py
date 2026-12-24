from __future__ import annotations

import math
import tempfile
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from combined_test.automation import AutomaticTestSettings, AutomaticTestState
from combined_test.devices import AutoIntegrationSearch, SpectrometerReaderThread
from combined_test.models import PowerMeterReading, SpectrumFrame, SpectrometerSettings
from combined_test.record_store import AttemptValidity
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings


class PointAutoIntegrationReaderTests(unittest.TestCase):
    def test_search_bounds_stay_within_device_limits(self):
        for device_min, device_max, expected in ((1, 2_000, (2_000, 2_000)),
                                               (1, 1_000_000, (3_800, 300_000)),
                                               (500_000, 600_000, (500_000, 500_000))):
            search = AutoIntegrationSearch(device_min, device_max, 100_000)
            self.assertEqual((search.minimum_us, search.maximum_us), expected)

    def test_target_is_eighty_to_ninety_percent_of_device_full_scale(self) -> None:
        for full_scale in (1_000.0, 65_535.0, 100_000.0):
            for fraction, accepted in ((0.5, False), (0.799, False), (0.8, True), (0.85, True), (0.9, True), (0.901, False)):
                with self.subTest(full_scale=full_scale, fraction=fraction):
                    search = AutoIntegrationSearch(1, 1_000_000, full_scale)
                    self.assertEqual(search.evaluate(50_000, full_scale * fraction)[1], accepted)

    def _run_reader(self, peak, *, on_frame=None, on_progress=None, before_read=None, center=976.0, averages=1, max_reads=80):
        reader = SpectrometerReaderThread(SpectrometerSettings(20_000, 0, average_frames=averages))
        generation = reader.begin_point_auto_integration()
        frames = []
        writes = []
        failures = []
        errors = []
        reads = [0]
        current_us = [0]

        class Device:
            def open_first(self):
                return 7

            def get_minimum_integration_time(self):
                return 1

            def get_maximum_integration_time(self):
                return 1_000_000

            def get_maximum_intensity(self):
                return 100_000.0

            def set_integration_time(self, value):
                current_us[0] = value
                writes.append((reads[0], value))

            def read_spectrum(self):
                reads[0] += 1
                value = peak(reads[0], current_us[0])
                if before_read:
                    before_read(reader, reads[0])
                return [974.0, 975.0, 976.0, 977.0, 978.0], [0.0, value / 2, value, value / 2, 0.0]

            def close(self):
                pass

        def capture(_reading):
            frame = reader.take_latest_spectrum()
            frames.append((reads[0], frame))
            if on_frame:
                on_frame(reader, frame, reads[0])

        def tick(_seconds):
            if reads[0] >= max_reads:
                reader.stop()
            return False

        reader.reading.connect(capture)
        reader.auto_integration_failed.connect(failures.append)
        reader.failed.connect(errors.append)
        if on_progress:
            reader.integration_progress_changed.connect(on_progress)
        with (
            patch("combined_test.devices.load_spectrometer_components", return_value=(Device, lambda _x, _y: SimpleNamespace(
                peak_wavelength_nm=center, centroid_nm=center, fwhm_nm=0.2,
            ))),
            patch.object(reader._stop_requested, "wait", side_effect=tick),
        ):
            reader.run()
        self.assertEqual(errors, [])
        return generation, frames, writes, failures

    def test_progress_reports_paired_raw_values_for_discarded_search_frames(self):
        progress = []

        def stop(reader, frame, _read):
            if frame.integration_ready:
                reader.stop()

        _generation, _frames, _writes, failures = self._run_reader(
            lambda _read, us: min(100_000, us * 2), on_frame=stop, on_progress=progress.append,
        )
        self.assertEqual(failures, [])
        self.assertTrue(any(p["stage"] == "adjusting" for p in progress))
        self.assertEqual(progress[-1]["stage"], "locked")
        for item in progress:
            self.assertEqual(item["peakCounts"], min(100_000, item["integrationTimeUs"] * 2))
            self.assertEqual(item["fullScaleCounts"], 100_000)

    def test_point_locks_then_collects_new_average_and_keeps_time_fixed(self) -> None:
        ready = []

        def capture(reader, frame, read):
            if frame.integration_ready:
                ready.append((read, frame))
                if len(ready) == 4:
                    reader.stop()

        generation, frames, writes, failures = self._run_reader(
            lambda read, _us: 85_000.0 if read <= 8 else 20_000.0,
            on_frame=capture, averages=3,
        )
        self.assertEqual(failures, [])
        self.assertEqual(writes, [(0, 20_000)])
        self.assertEqual(ready[0][0], 8)  # Five center samples, then three entirely new frames.
        self.assertEqual(ready[0][1].intensity, [0.0, 42_500.0, 85_000.0, 42_500.0, 0.0])
        self.assertEqual(ready[-1][1].peak_intensity, 20_000.0)
        self.assertTrue(all(frame.acquisition_generation == generation for _, frame in frames))
        self.assertTrue(all(frame.integration_time_us == 20_000 for _, frame in frames))

    def test_saturation_decreases_time_without_a_valid_center(self) -> None:
        _generation, _frames, writes, failures = self._run_reader(
            lambda _read, _us: 100_000.0, center=math.nan, max_reads=14,
        )
        self.assertLess(writes[1][1], writes[0][1])
        self.assertEqual(writes[1][0], 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["adjustment_count"], 10)

    def test_new_point_rearms_search_and_rejects_in_flight_previous_frame(self) -> None:
        generations = []
        ready = []

        def during_read(reader, read):
            if read == 9:
                generations.append(reader.begin_point_auto_integration())

        def capture(reader, frame, read):
            if frame.integration_ready:
                ready.append((read, frame))
                if generations and frame.acquisition_generation == generations[0]:
                    reader.stop()

        first, frames, writes, failures = self._run_reader(
            lambda read, us: 85_000.0 if read <= 9 else min(100_000.0, us * 2.0),
            before_read=during_read, on_frame=capture, averages=3,
        )
        self.assertEqual(failures, [])
        self.assertEqual(generations, [first + 1])
        self.assertNotIn(9, [read for read, _frame in frames])
        self.assertEqual([frame.acquisition_generation for _, frame in ready], [first, first + 1])
        self.assertGreater(len(writes), 1)
        final = ready[-1][1]
        self.assertTrue(80_000 <= final.peak_intensity <= 90_000)
        self.assertEqual(final.peak_intensity, final.integration_time_us * 2.0)

    def test_fixed_time_request_cancels_an_in_flight_point_adjustment(self):
        def switch(reader, read):
            if read == 3:
                reader.use_fixed_integration_time(25_000)

        def stop(reader, frame, _read):
            if frame.acquisition_generation == 0:
                reader.stop()

        _generation, frames, writes, failures = self._run_reader(
            lambda _read, _us: 85_000.0, before_read=switch, on_frame=stop,
        )
        self.assertEqual(failures, [])
        self.assertNotIn(3, [read for read, _frame in frames])
        self.assertEqual(writes, [(0, 20_000), (3, 25_000)])
        self.assertEqual(frames[-1][1].integration_time_us, 25_000)
        self.assertTrue(frames[-1][1].integration_ready)

    def test_stop_during_adjustment_does_not_publish_a_ready_point(self):
        def stop(reader, read):
            if read == 3:
                reader.stop()

        _generation, frames, _writes, failures = self._run_reader(
            lambda _read, _us: 85_000.0, before_read=stop,
        )
        self.assertEqual(failures, [])
        self.assertTrue(frames)
        self.assertTrue(all(not frame.integration_ready for _read, frame in frames))


class PointAutoIntegrationWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.backend = HeadlessBackend(JsonSettings(Path(self.directory.name) / "settings.json"))
        self.station = self.backend.runtime

    def tearDown(self):
        self.backend.export_worker.graceful_stop()
        self.directory.cleanup()

    def test_progress_snapshot_refreshes_without_a_spectrum_and_freezes_on_completion(self):
        station = self.station
        station.configuration.update(autoIntegration=True, integrationTimeUs=123_456)
        station.automatic.settings = AutomaticTestSettings(use_spectrometer=True)
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station._automatic_spectrum_generation = 2
        progress = dict(acquisitionGeneration=2, stage="adjusting", integrationTimeUs=20_000,
                        peakCounts=40_000, fullScaleCounts=100_000, adjustmentCount=1)
        station._on_integration_progress(progress)
        snapshot = self.backend.snapshot()["automaticTest"]["integration"]
        self.assertEqual(snapshot["integrationTimeUs"], 20_000)
        self.assertEqual(snapshot["peakPercent"], 40.0)
        self.assertFalse(snapshot["inRange"])
        self.assertEqual(station.spectrum_revision, 0)
        station._on_integration_progress({**progress, "stage": "locked", "integrationTimeUs": 42_500, "peakCounts": 85_000})
        station._on_integration_progress({**progress, "acquisitionGeneration": 1})
        self.assertEqual(self.backend.snapshot()["automaticTest"]["integration"]["peakPercent"], 85.0)
        station.automatic.state = AutomaticTestState.COMPLETED
        station._on_integration_progress({**progress, "peakCounts": 0})
        snapshot = self.backend.snapshot()["automaticTest"]["integration"]
        self.assertEqual(snapshot["stage"], "completed")
        self.assertEqual(snapshot["peakPercent"], 85.0)
        self.assertTrue(snapshot["inRange"])
        station.configuration["autoIntegration"] = False
        self.assertIsNone(self.backend.snapshot()["automaticTest"]["integration"])

    def test_automatic_start_preserves_auto_integration_checkbox(self):
        station = self.station
        station.configuration["autoIntegration"] = True
        station.power_meter_reader = MagicMock(is_ready=True)
        station.spectrometer_reader = MagicMock(is_ready=True)
        settings = AutomaticTestSettings(use_spectrometer=True)
        with (
            patch.object(station, "_require_output_safety"),
            patch.object(station, "configure"),
            patch.object(station, "_select_latest_test_reference"),
            patch.object(station, "_require_automatic_ready", return_value=settings),
            patch.object(station, "_begin_recording_session"),
            patch("tauri_bridge.station_automatic.threading.Thread"),
        ):
            station.start_automatic({})
        self.assertTrue(station.configuration["autoIntegration"])

    def test_fresh_measurement_rejects_unlocked_or_previous_point_frames(self):
        station = self.station
        station.configuration["autoIntegration"] = True
        station.automatic.settings = AutomaticTestSettings(use_spectrometer=True)
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station._automatic_spectrum_generation = 2
        station.latest_power = PowerMeterReading(1, 2, True, 0, 5, 2, stability_generation=7)
        station.spectrum_revision = 12
        station.latest_wavelength_stable = True
        good = SpectrumFrame([975, 976, 977], [0, 85, 0], None,
                             acquisition_generation=2, integration_time_us=20_000, integration_ready=True)
        for frame, accepted in ((replace(good, acquisition_generation=1), False),
                                (replace(good, integration_ready=False), False), (good, True)):
            station.latest_spectrum = frame
            result = station._fresh_automatic_measurement(stability_generation=7, spectrum_revision=11, use_spectrometer=True)
            self.assertEqual(result is not None, accepted)

    def test_fresh_measurement_uses_the_spectrum_state_at_lock_release(self):
        station = self.station
        station.configuration["autoIntegration"] = True
        station.latest_power = PowerMeterReading(1, 2, True, 0, 5, 2, stability_generation=7)
        frame = SpectrumFrame([975, 976, 977], [0, 85, 0], None, acquisition_generation=2)
        lock = station._lock

        @contextmanager
        def publish_next_frame_after_snapshot(generation, wavelength_stable):
            with lock:
                yield
            with lock:
                station.latest_spectrum = replace(frame, acquisition_generation=generation)
                station.spectrum_revision = 13
                station.latest_wavelength_stable = wavelength_stable
                station._automatic_spectrum_generation = generation

        for before, after, accepted in (
            ((2, False), (2, True), False),
            ((1, True), (2, True), False),
            ((2, True), (3, False), True),
        ):
            with self.subTest(before=before, after=after):
                station.latest_spectrum = frame
                station.spectrum_revision = 12
                station._automatic_spectrum_generation, station.latest_wavelength_stable = before
                with patch.object(station, "_lock", publish_next_frame_after_snapshot(*after)):
                    result = station._fresh_automatic_measurement(
                        stability_generation=7, spectrum_revision=11, use_spectrometer=True,
                    )
                self.assertEqual(result, (station.latest_power, frame) if accepted else None)

    def test_calibration_saturation_is_not_mistaken_for_a_fixed_point_failure(self):
        station = self.station
        station.configuration["autoIntegration"] = True
        station.automatic.settings = AutomaticTestSettings(use_spectrometer=True)
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station._automatic_spectrum_generation = 2
        reader = SpectrometerReaderThread(SpectrometerSettings(20_000, 0))
        reader.full_scale_counts = 100_000
        reader._point_generation = 2
        reader._point_integration_ready = False
        station.spectrometer_reader = reader
        reader.reading.connect(station._on_spectrometer_reading)
        with patch.object(station, "_request_automatic_point_retry") as retry:
            reader._publish_averaged_spectrum([975, 976, 977], [100_000] * 3)
            self.assertFalse(station.latest_wavelength_stable)
            retry.assert_not_called()
            # A later clipped frame at the frozen exposure retains the existing
            # safety pause; it cannot silently enter the point's final average.
            reader._point_integration_ready = True
            reader._publish_averaged_spectrum([975, 976, 977], [100_000] * 3)
        retry.assert_called_once()
        self.assertEqual(retry.call_args.args[0], AttemptValidity.SATURATED)

    def test_failed_point_adjustment_pauses_and_stale_failure_is_ignored(self):
        station = self.station
        station.configuration["autoIntegration"] = True
        station.automatic.settings = AutomaticTestSettings(use_spectrometer=True)
        station.automatic.currents = (2.0,)
        station.automatic.current_index = 0
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station._automatic_spectrum_generation = 2
        details = dict(acquisition_generation=1, peak_counts=10_000, full_scale_counts=100_000,
                       integration_time_us=300_000, adjustment_count=10)
        with (
            patch.object(station, "_schedule_pause_safety_timeout"),
            patch.object(station.record_store, "record_invalid_attempt") as invalid,
        ):
            station._on_auto_integration_failed(details)
            invalid.assert_not_called()
            self.assertEqual(station.automatic.state, AutomaticTestState.WAITING_STABLE)
            station._on_auto_integration_failed({**details, "acquisition_generation": 2})
        self.assertEqual(station.automatic.state, AutomaticTestState.PAUSED)
        self.assertFalse(station._automatic_resume.is_set())
        self.assertEqual(invalid.call_args.args[1], AttemptValidity.WEAK_SIGNAL)
        self.assertIn("retry_point", station.automatic_pause_actions)
        self.assertIn("80%～90%", station.automatic.pause_reason)

    def test_failed_overexposure_keeps_current_and_allows_fixed_time_retry(self):
        station = self.station
        station.configuration["autoIntegration"] = True
        station.automatic.settings = AutomaticTestSettings(use_spectrometer=True)
        station.automatic.currents = (2.0,)
        station.automatic.current_index = 0
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station._automatic_spectrum_generation = 2
        station.spectrometer_reader = MagicMock(is_ready=True)
        with (
            patch.object(station, "_schedule_pause_safety_timeout"),
            patch.object(station.record_store, "record_invalid_attempt") as invalid,
        ):
            station._on_auto_integration_failed(dict(
                acquisition_generation=2, peak_counts=100_000, full_scale_counts=100_000,
                integration_time_us=3_800, adjustment_count=10,
            ))
        self.assertEqual(invalid.call_args.args[1], AttemptValidity.SATURATED)
        self.assertTrue(station._automatic_pause_holds_current)
        self.assertIn("adjust_spectrum", station.automatic_pause_actions)
        station.resume_automatic("adjust_spectrum", {"integrationTimeUs": 2_000})
        self.assertFalse(station.configuration["autoIntegration"])
        station.spectrometer_reader.use_fixed_integration_time.assert_called_once_with(2_000)
        self.assertTrue(station._automatic_retry_requested)

    def test_two_current_points_adjust_then_record_full_fixed_exposure_spectra(self):
        """Run real reader, point lifecycle and journal with deterministic devices."""
        station = self.station
        clock = [100.0]
        power_generation = [0]
        power_stable_at = [math.inf]
        point_searches = []
        current = [0.0]
        current_us = [20_000]
        exposure_writes = []
        ready_frames = []
        permit = threading.Event()
        completed = threading.Event()
        wavelength = [974.0, 975.0, 976.0, 977.0, 978.0]
        reader = SpectrometerReaderThread(SpectrometerSettings(20_000, 0, average_frames=3))
        station.spectrometer_reader = reader
        station.power_meter_reader = MagicMock(is_ready=True)
        station.configuration.update({"autoIntegration": True, "integrationTimeUs": 20_000, "sn": "OFFLINE-POINTS"})
        settings = AutomaticTestSettings(initial_current_a=2, target_current_a=4, current_step_a=2,
                                         use_spectrometer=True, point_timeout_s=20)
        station.automatic.start(settings, power_meter_ready=True, spectrum_meter_ready=True)
        station.record_store.begin_session(Path(self.directory.name), "OFFLINE-POINTS", datetime.now(),
                                          mode="automatic", settings=dict(station.configuration))
        station.record_store.configure_sequence(station.automatic.currents)

        class Device:
            def open_first(self):
                return 7

            def get_minimum_integration_time(self):
                return 1

            def get_maximum_integration_time(self):
                return 1_000_000

            def get_maximum_intensity(self):
                return 100_000

            def set_integration_time(self, us):
                current_us[0] = us
                exposure_writes.append((current[0], us))

            def read_spectrum(self):
                completed.set()
                if not permit.wait(2):
                    raise RuntimeError("offline frame pump timed out")
                permit.clear()
                peak = min(100_000, current_us[0] * current[0] * 2)
                return wavelength, [0, peak / 2, peak, peak / 2, 0]

            def close(self):
                completed.set()

        def reset_power():
            power_generation[0] += 1
            return power_generation[0]

        def step(seconds):
            clock[0] = round(clock[0] + seconds, 6)
            station._on_power_reading(PowerMeterReading(
                clock[0], current[0] * 2, clock[0] >= power_stable_at[0], 0, 5, current[0] * 2,
                stability_generation=power_generation[0], transaction_started_monotonic_s=clock[0],
            ))
            completed.clear()
            permit.set()
            self.assertTrue(completed.wait(2), "reader did not finish the permitted frame")
            return False

        def on_reading(reading):
            station._on_spectrometer_reading(reading)
            frame = station.latest_spectrum
            if frame.integration_ready and frame.acquisition_generation:
                ready_frames.append((current[0], frame))

        def set_current(value):
            current[0] = value
            power_stable_at[0] = clock[0] + 0.25

        begin_point = reader.begin_point_auto_integration

        def start_search():
            self.assertTrue(station.latest_power.stable)
            self.assertEqual(station.latest_power.stability_generation, power_generation[0])
            self.assertGreaterEqual(clock[0], power_stable_at[0])
            point_searches.append(current[0])
            return begin_point()

        station.power_meter_reader.reset_stability_window.side_effect = reset_power
        reader.reading.connect(on_reading)
        reader.integration_time_changed.connect(station._on_integration_changed)
        reader.auto_integration_failed.connect(station._on_auto_integration_failed)
        reader.integration_progress_changed.connect(station._on_integration_progress)
        errors = []
        reader.failed.connect(errors.append)
        supply = MagicMock()
        supply.read_output_voltage.return_value = 12.0
        with (
            patch("combined_test.devices.load_spectrometer_components", return_value=(Device, lambda _x, _y: SimpleNamespace(
                peak_wavelength_nm=976.0, centroid_nm=976.0, fwhm_nm=0.2,
            ))),
            patch.object(reader._stop_requested, "wait", return_value=False),
            patch("tauri_bridge.station_automatic.time.monotonic", side_effect=lambda: clock[0]),
            patch("tauri_bridge.station_automatic.time.sleep", side_effect=step),
            patch.object(station._automatic_stop, "wait", side_effect=step),
            patch.object(station, "_set_automatic_current", side_effect=set_current),
            patch.object(reader, "begin_point_auto_integration", side_effect=start_search),
            patch.object(station, "_reserve_power_supply_command"),
            patch.object(station, "_require_power_supply", return_value=supply),
        ):
            reader.start()
            self.assertTrue(completed.wait(2))
            try:
                for index, value in enumerate(station.automatic.currents):
                    station.automatic.current_index = index
                    station._run_automatic_point(index, value, settings)
            finally:
                reader.stop()
                permit.set()
                self.assertTrue(reader.wait(2_000))
        self.assertEqual(errors, [])
        self.assertEqual(point_searches, [2.0, 4.0])
        attempts = station.record_store.list_attempts(station.record_store.current_session.session_id)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(station.configuration["autoIntegration"])
        self.assertNotEqual(attempts[0].integration_time_us, attempts[1].integration_time_us)
        for current_a, attempt in zip((2.0, 4.0), attempts):
            record = station.record_store.pending_records[current_a]
            self.assertEqual(record.wavelength, wavelength)
            self.assertEqual(max(record.intensity), attempt.integration_time_us * current_a * 2)
            self.assertTrue(80_000 <= max(record.intensity) <= 90_000)
            point_frames = [frame for value, frame in ready_frames if value == current_a]
            self.assertTrue(point_frames)
            self.assertEqual({frame.integration_time_us for frame in point_frames}, {attempt.integration_time_us})
            self.assertEqual({frame.acquisition_generation for frame in point_frames}, {int(current_a / 2)})


if __name__ == "__main__":
    unittest.main()
