from __future__ import annotations

import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import numpy as np

from combined_test.automation import AutomaticTestSettings, AutomaticTestState
from combined_test.core import PowerStabilityDetector
from combined_test.devices import PowerMeterReaderThread
from combined_test.models import PowerMeterReading, PowerMeterSettings
from combined_test.power_plateau import ALGORITHM
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.power_point import PowerAdvanceBlocked
from tauri_bridge.settings import JsonSettings
from tools.power_meter_mvp import OphirPowerMeter


class OphirReaderTests(unittest.TestCase):
    def test_floor_follows_live_probe_on_same_usb_meter(self):
        for model, expected in (("L1500W-LP2", True), ("1500W-BB", True),
                                ("50(150)A-BB-26", False), ("L15000W-LP2", False), ("", False)):
            with self.subTest(model=model):
                controller = MagicMock()
                controller.ScanUSB.return_value = ("TEST",)
                controller.OpenUSBDevice.return_value = 42
                controller.GetSensorInfo.return_value = ("PROBE", "Thermopile", model)
                with patch("tools.power_meter_mvp._create_ophir_controller",
                           return_value=(controller, MagicMock())):
                    meter = OphirPowerMeter("OPHIR::USB::TEST")
                meter.test = MagicMock(return_value="OK")
                meter.set_wavelength = MagicMock()
                reader = PowerMeterReaderThread(PowerMeterSettings(
                    "OPHIR::USB::TEST", 974., 1.022, 50, 5., .2, "ophir",
                ))
                samples, errors = [], []

                def read():
                    meter.last_sample_time_s = len(samples)/15
                    return (13.9, 14., 14.1, 14.)[(len(samples)//30) % 4]

                def capture(sample):
                    samples.append(sample)
                    if len(samples) == 181:
                        reader.stop()

                meter.read_power_w = read
                reader.reading.connect(capture)
                reader.failed.connect(errors.append)
                with patch("tools.power_meter_mvp.OphirPowerMeter", return_value=meter), \
                     patch("combined_test.devices.time") as clock, \
                     patch.object(reader._stop_requested, "wait", return_value=False):
                    clock.monotonic.side_effect = lambda: len(samples)/15
                    reader.run()
                self.assertEqual(errors, [])
                self.assertEqual(len(samples), 181)
                self.assertEqual(reader.ophir_1500w, expected)
                self.assertEqual(samples[-1].ophir_1500w, expected)
                self.assertFalse(any(s.stable for s in samples[:105 if expected else 150]))
                self.assertEqual(any(s.stable for s in samples), expected)
                self.assertAlmostEqual(samples[-1].stability_limit_w,
                                       .275 if expected else (29*14.+14.1)/30*1.022*.002)

    def test_1500w_reader_recognizes_raw_whole_watt_grid_before_gain(self):
        meter = MagicMock(is_1500w_probe=True)
        meter.test.return_value = "OK"
        reader = PowerMeterReaderThread(PowerMeterSettings(
            "OPHIR::USB::TEST", 974., 1.022, 50, 5., .2, "ophir",
        ))
        readings, failures = [], []

        def read():
            i = len(readings)
            meter.last_sample_time_s = i/15
            return (301., 302., 303., 304., 303., 302.)[(i//15) % 6]

        def capture(sample):
            readings.append(sample)
            if len(readings) >= 451:
                reader.stop()

        meter.read_power_w = read
        reader.reading.connect(capture)
        reader.failed.connect(failures.append)
        with patch("tools.power_meter_mvp.OphirPowerMeter", return_value=meter), \
             patch("combined_test.devices.time") as clock, \
             patch.object(reader._stop_requested, "wait", return_value=False):
            clock.monotonic.side_effect = lambda: len(readings)/15
            reader.run()
        self.assertFalse(failures)
        self.assertEqual(len(readings), 451)
        self.assertEqual(readings[-1].power_w, 301.*1.022)
        self.assertTrue(all(r.stable for r in readings[-151:]))

    def test_ophir_timestamp_follows_the_selected_valid_com_frame(self):
        meter = OphirPowerMeter.__new__(OphirPowerMeter)
        meter.controller = MagicMock()
        meter.handle, meter.channel, meter._stream_started = 1000, 0, True
        meter.controller.GetData.return_value = ((20.,20.1,math.nan), (1000.,1067.,1134.), (0,0,0))
        self.assertEqual(meter.read_power_w(),20.1)
        self.assertEqual(meter.last_sample_time_s,1.067)

    def test_reader_passes_meter_time_and_raw_values_before_gain(self):
        meter = MagicMock()
        meter.test.return_value = "OK"
        meter.last_sample_time_s = 8.667
        meter.read_power_w.return_value = 20.1
        reader = PowerMeterReaderThread(PowerMeterSettings(
            "OPHIR::USB::TEST", 976., 1.022, 50, 5., .2, "ophir",
        ))
        samples = []

        def capture(sample):
            samples.append(sample)
            reader.stop()

        reader.reading.connect(capture)
        with patch("tools.power_meter_mvp.OphirPowerMeter", return_value=meter):
            reader.run()
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].meter_time_s, 8.667)
        self.assertEqual(samples[0].raw_power_w, 20.1)
        self.assertAlmostEqual(samples[0].power_w, 20.1*1.022)


class OphirAutomaticFlowTests(unittest.TestCase):
    """Mock the device boundary and clock. Drive real point, hold and command code."""

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        backend = HeadlessBackend(JsonSettings(Path(root.name) / "test.json"))
        self.addCleanup(backend.export_worker.graceful_stop, timeout_s=5.)
        self.st = st = backend.runtime
        st.power_supply_kind = "tdk"
        st.configuration.update(powerMeterDriverKind="ophir", softwareGain=1.022,
                                selectedScriptId="standard", autoIntegration=False)
        st.power_meter_reader = MagicMock(is_ready=True)
        st.power_meter_reader.reset_stability_window.return_value = 7
        st.automatic.settings = AutomaticTestSettings(use_spectrometer=False, point_timeout_s=120.)
        st.automatic.currents = (1., 1.5)
        st.automatic.current_index = 0
        st.automatic.dwell_times_s = (0.,0.)
        self.supply = MagicMock(output_enabled=True)
        self.supply.read_output_voltage.return_value = 12.
        self.queue = self.enterContext(patch.object(st.record_store, "queue"))
        self.enterContext(patch.object(st, "_require_power_supply", return_value=self.supply))
        self.enterContext(patch.object(st, "_start_tdk_voltage_read_burst"))
        self.enterContext(patch.object(st, "_wait_for_automatic_acquisition"))
        self.enterContext(patch.object(st, "_await_automatic_resume", return_value=0.))
        self.now = 100.
        self.trace_start = None
        self.frame = 0
        self.connection = 0
        self.trace = lambda i: 20. + (i % 2)*.1
        self.common = PowerStabilityDetector()
        st.power_meter_reader.reset_stability_window.side_effect = lambda: self.common.reset() or 7
        st.power_meter_reader.restart_confirmation.side_effect = self.common.reset
        clock = MagicMock()
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = self.advance
        self.enterContext(patch("tauri_bridge.station_runtime.time", clock))
        self.enterContext(patch("tauri_bridge.station_automatic.time", clock))
        self.enterContext(patch("tauri_bridge.snapshot_builder.time", clock))
        self.enterContext(patch.object(st._automatic_stop, "wait", side_effect=self.advance))

    def advance(self, duration):
        # Round a requested positive sleep up, including a residual fraction
        # of one clock tick at the CH341 command interval boundary.
        end = math.nextafter(self.now + duration, math.inf) if duration > 0 else self.now
        # The reference trace starts at the first measurement point. A ramp
        # consumes wall time, not the first frames of that point's fixture.
        if self.trace_start is None:
            if self.st.automatic.state == AutomaticTestState.SETTING_CURRENT:
                self.now = end
                return False
            self.trace_start = self.now
        while self.trace_start + self.frame/15 <= end + 1e-9:
            stamp = self.frame / 15
            self.now = self.trace_start + stamp
            raw = self.trace(self.frame)
            self.st.power_meter_reader.ophir_1500w = self.common.ophir_1500w
            power = raw * 1.022
            result = self.common.add_sample(stamp, power)
            self.st._on_power_reading(PowerMeterReading(
                stamp, power, result.stable, result.span_w, result.window_s, result.median_w,
                stability_generation=7, stability_percent=result.stability_percent,
                ophir_1500w=self.common.ophir_1500w,
                review_reason=result.review_reason, stable_duration_s=result.stable_duration_s,
                stability_limit_w=result.effective_limit_w, stability_two_sigma_w=result.two_sigma_w,
                stability_drift_w=result.drift_w, connection_generation=self.connection,
                transaction_started_monotonic_s=self.trace_start + stamp, meter_time_s=stamp, raw_power_w=raw,
            ))
            self.frame += 1
        # The last 15 Hz frame may be within floating point tolerance of
        # the requested end. Never move the simulated host clock backwards.
        self.now = max(self.now, end)
        return False

    def run_first(self):
        self.st._run_automatic_point(0, 1., self.st.automatic.settings)

    def step(self):
        self.st.automatic.current_index = 1
        self.st.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
        self.st._set_automatic_current(1.5)

    def test_real_point_ignores_early_noise_exemption_and_keeps_gain_and_median(self):
        self.run_first()
        self.assertGreater(self.now, 110.)
        self.assertLess(self.now, 111.)
        self.queue.assert_called_once()
        point = self.queue.call_args.args[0]
        self.assertEqual(point.power_w, self.st.latest_power.stable_median_w)
        self.assertIn(point.power_w, [20.*1.022, 20.1*1.022])
        self.assertNotIn("stability_percent", self.queue.call_args.kwargs)
        self.assertEqual(self.queue.call_args.kwargs["power_stability"], {"algorithm": ALGORITHM})
        self.step()
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.), call(1.5)])
        self.assertIsNone(self.st._power_point)

    def test_no_next_write_when_reading_becomes_stale(self):
        self.run_first()
        self.now += .4
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])

    def test_ch341_ordinary_and_final_hold_are_additional_to_plateau(self):
        self.st.power_supply_kind = "ch341"
        self.run_first()
        self.assertGreaterEqual(self.now, 115.)
        self.assertLess(self.now, 116.)
        self.st.automatic.current_index = 1
        start = self.now + self.st._power_supply_command_delay()
        self.st._run_automatic_point(1, 1.5, self.st.automatic.settings)
        self.assertGreaterEqual(self.now-start, 20.)
        self.assertLess(self.now-start, 21.)
        self.assertEqual(self.supply.set_current.call_args_list, [call(1.), call(1.5)])
        self.assertEqual(self.queue.call_count, 2)

    def test_random_high_power_waits_for_plateau_and_post_voltage_frame(self):
        values = np.round(200 + (np.random.default_rng(81630254).random(1800) - .5)*.2, 1)
        self.trace = lambda i: float(values[i])
        self.run_first()
        self.assertGreater(self.now, 110.)
        self.assertLess(self.now, 111.)
        self.queue.assert_called_once()

    def test_lost_stability_while_waiting_for_command_slot_does_not_retry_ch341(self):
        self.run_first()
        self.st.power_supply_kind = "ch341"

        def instability(_delay):
            self.trace = lambda _: 20.5
            self.advance(.1)

        with patch.object(self.st, "_power_supply_command_delay", side_effect=[.1, 0.]), \
                patch.object(self.st, "_wait_power_supply_command_interval", side_effect=instability):
            with self.assertRaises(PowerAdvanceBlocked):
                self.step()
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])

    def test_lost_stability_during_voltage_discards_voltage_and_requalifies(self):
        def voltage():
            if self.supply.read_output_voltage.call_count == 1:
                self.trace = lambda _: 20.5
                self.advance(.1)
                self.trace = lambda i: 20. + (i%2)*.1
                return 9.
            return 12.

        self.supply.read_output_voltage.side_effect = voltage
        self.run_first()
        self.queue.assert_called_once()
        self.assertEqual(self.supply.read_output_voltage.call_count, 2)
        self.assertGreater(self.now, 120.)
        self.assertEqual(self.queue.call_args.kwargs["voltage_raw_v"], 12.)

    def test_timeout_never_records_or_increases(self):
        self.trace = lambda i: 200. + .1*math.floor(.12*i/15*10 + math.sin(2*math.pi*i/15)+.5)
        with self.assertRaises(TimeoutError):
            self.run_first()
        self.queue.assert_not_called()
        self.supply.read_output_voltage.assert_not_called()
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])
        self.assertAlmostEqual(self.now, 220.2, places=5)

    def test_first_plateau_at_timeout_has_no_time_for_voltage_confirmation(self):
        self.st.automatic.settings = replace(self.st.automatic.settings, point_timeout_s=10.)
        with self.assertRaises(TimeoutError):
            self.run_first()
        self.queue.assert_not_called()
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])

    def test_reader_replacement_reconnection_pause_and_generation_change_invalidate(self):
        self.run_first()
        st = self.st
        reader = st.power_meter_reader
        st.power_meter_reader = MagicMock(is_ready=True)
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        st.power_meter_reader = reader
        st._automatic_pause_generation += 1
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        self.connection += 1
        self.advance(.1)
        self.assertFalse(st.latest_power.stable)
        self.advance(20.)
        self.assertTrue(st.latest_power.stable)
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        st._on_power_reading(replace(st.latest_power, stability_generation=8))
        self.assertFalse(st.latest_power.stable)
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])

    def test_common_criteria_and_manual_restore(self):
        st = self.st
        for driver in ("ophir","laserpoint","caihuang","coherent","gentec","fieldbest"):
            st.configuration["powerMeterDriverKind"] = driver
            st.automatic.set_state(AutomaticTestState.WAITING_STABLE)
            st._begin_automatic_measurement_window(1.)
            self.advance(9.9)
            self.assertFalse(st.latest_power.stable)
            self.advance(.3)
            self.assertTrue(st.latest_power.stable)
            st._restore_manual_power_stability()
            self.assertIsNone(st._power_point)

    def test_impossible_timeout_rejected_before_start(self):
        self.st.configuration["pointTimeoutS"] = 9.
        with self.assertRaisesRegex(ValueError, "单点超时"):
            self.st._automatic_settings()

    def test_insufficient_poll_rate_rejected_for_ophir_liv_only(self):
        self.st.configuration["powerMeterIntervalMs"] = 500
        with self.assertRaisesRegex(ValueError, "200 ms"):
            self.st._automatic_settings()
        self.st.configuration["powerMeterDriverKind"] = "laserpoint"
        self.st.configuration["powerMeterIntervalMs"] = 100
        self.st._automatic_settings()

    def test_session_identifies_trial_and_preserves_other_meter_metadata(self):
        with patch.object(self.st.record_store, "begin_session") as begin, \
                patch.object(self.st.record_store, "configure_sequence"):
            self.st._begin_recording_session(self.st.automatic.settings)
            metadata = begin.call_args.kwargs["settings"]["powerStability"]
            self.assertEqual(metadata["algorithm"], ALGORITHM)
            self.assertNotIn("rawStepW", metadata)
            self.st.configuration["powerMeterDriverKind"] = "laserpoint"
            self.st._begin_recording_session(self.st.automatic.settings)
            self.assertEqual(begin.call_args.kwargs["settings"]["powerStability"],
                             {"algorithm": ALGORITHM})

    def test_missing_device_timestamp_cannot_use_host_clock_to_advance(self):
        self.run_first()
        self.st._on_power_reading(replace(self.st.latest_power, meter_time_s=None))
        self.assertFalse(self.st.latest_power.stable)
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])

    def run_plan(self):
        self.shutdown = self.enterContext(patch.object(self.st, "safe_ramp_down"))
        self.enterContext(patch.object(self.st.record_store, "complete_session"))
        self.enterContext(patch.object(self.st.record_store, "record_invalid_attempt"))
        self.enterContext(patch.object(self.st, "_queue_automatic_export"))
        self.enterContext(patch.object(self.st, "_request_automatic_point_retry",
                                       side_effect=AssertionError("unexpected retry")))
        self.enterContext(patch("tauri_bridge.station_automatic._LOGGER"))
        self.st._run_automatic()
        self.shutdown.assert_called_once()
        self.assertIsNone(self.st._power_point)

    def test_1500w_ch341_all_ten_points_pass_confirmation_and_hold(self):
        self.st.power_supply_kind = "ch341"
        self.st._automatic_command_generation = self.st.command_safety.token()
        self.enterContext(patch.object(self.st, "set_output"))
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5, software_gain=1.022)
        self.st.automatic.currents = tuple(range(2, 21, 2))
        self.st.automatic.dwell_times_s = (0.,) * 10
        started, saved = [], []

        def set_current(amps):
            started.append(self.now)
            if amps == 4.:
                self.trace = lambda i: (47.4, 47.8)[(i//30) % 2]
            elif amps == 6.:
                self.trace = lambda i: round(80.2 + .4*math.sin(2*math.pi*i/75), 1)
            elif amps == 2.:
                self.trace = lambda i: 14.
            elif amps == 20.:
                self.trace = lambda i: (301., 302., 303., 304., 303., 302.)[(i//15) % 6]
            else:
                center = (115., 148., 180., 211., 241., 270.)[int(amps/2)-4]
                self.trace = lambda i: round(center*(1+.003*math.sin(2*math.pi*i/75))/1.022, 1)

        self.supply.set_current.side_effect = set_current
        self.queue.side_effect = lambda *args, **kwargs: saved.append(self.now)
        self.run_plan()
        self.assertEqual(self.st.automatic_terminal_outcome, "succeeded", self.st.automatic_terminal_reason)
        self.assertEqual(self.supply.set_current.call_args_list, [call(a) for a in range(2, 21, 2)])
        self.assertEqual([args.args[0].current_a for args in self.queue.call_args_list], list(range(2, 21, 2)))
        for index in range(10):
            self.assertGreaterEqual(saved[index] - started[index], 12.)
            if index:
                self.assertGreaterEqual(started[index] - saved[index-1], 1.)
        self.assertLess(saved[-1] - started[-1], 20.)
        self.assertIn(self.queue.call_args_list[1].args[0].power_w, (47.4*1.022, 47.8*1.022))

    def review(self):
        return self.st.backend.snapshot({"view": "automatic"})["automaticTest"]["stability"].get("advanceReview")

    def test_1500w_timeout_validation_uses_five_second_hold_only_for_known_probe(self):
        st = self.st
        st.power_supply_kind = "ch341"
        st.configuration.update(pointTimeoutS=16., rampDownIntervalS=1.2)
        with self.assertRaisesRegex(ValueError, "单点超时"):
            st._automatic_settings()
        st.power_meter_reader.ophir_1500w = True
        self.assertEqual(st._automatic_settings().point_timeout_s, 16.)
        st.configuration["pointTimeoutS"] = 13.
        self.assertEqual(st._automatic_settings().point_timeout_s, 13.)
        st.configuration["pointTimeoutS"] = 12.
        with self.assertRaisesRegex(ValueError, "单点超时"):
            st._automatic_settings()

    def test_live_probe_sets_manual_and_automatic_confirmation_and_last_hold(self):
        st = self.st
        st.power_supply_kind = "ch341"
        st.automatic.current_index = 1
        for driver, identified, confirm, hold in (
            ("ophir", True, 5., 5.), ("ophir", False, 8., 10.),
            ("laserpoint", False, 8., 10.), ("caihuang", False, 8., 10.),
        ):
            st.configuration["powerMeterDriverKind"] = driver
            st.power_meter_reader.ophir_1500w = identified
            snapshot = st.backend.snapshot({"view": "automatic"})
            status = snapshot["automaticTest"]["stability"]
            self.assertEqual(status["requiredS"], confirm)
            self.assertEqual(status["holdRequiredS"], hold)
            self.assertEqual(snapshot["devices"]["powerMeter"]["confirmationRequiredS"], confirm)

    def test_flat_1500w_single_point_confirms_in_five_and_holds_five(self):
        self.st.power_supply_kind = "ch341"
        self.st.automatic.currents = (20.,)
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 315.
        self.st._run_automatic_point(0, 20., self.st.automatic.settings)
        self.assertGreaterEqual(self.now, 112.)
        self.assertLess(self.now, 112.5)
        self.assertEqual(self.queue.call_args.kwargs["stable_window_s"], 5.)
        self.assertEqual(self.queue.call_args.args[0].power_w, 315.*1.022)
        self.supply.read_output_voltage.assert_called_once()
        self.queue.assert_called_once()

    def test_1500w_swing_waits_for_live_recovery_without_extra_confirmation(self):
        st = self.st
        st.power_supply_kind = "ch341"
        st.automatic.currents = (2., 4., 6., 8.)
        st.automatic.dwell_times_s = (0.,) * 4
        st.automatic.current_index = 2
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda i: round(80.2 + (.55 if i < 240 else .66)*math.sin(2*math.pi*i/75), 1)
        st._run_automatic_point(2, 6., st.automatic.settings)
        st.automatic.current_index = 3
        st.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
        self.assertEqual(self.review()["phase"], "interval")
        while st.latest_power.stable and self.frame < 320:
            self.advance(1/15)
        self.assertFalse(st.latest_power.stable)
        self.assertEqual(self.review(), {"phase": "swing", "fromA": 6., "toA": 8.,
                                         "elapsedS": 0., "requiredS": None})
        self.assertFalse(st._advance_ready(st._power_point, automatic=True))
        started = self.now
        st._set_automatic_current(8.)
        self.assertTrue(st.latest_power.stable)
        self.assertLess(self.now - started, 1.)
        self.assertIsNone(self.review())
        self.assertEqual(self.supply.set_current.call_args_list, [call(6.), call(8.)])
        self.queue.assert_called_once()

    def test_1500w_ch341_recovers_in_command_gap_without_duplicate_record(self):
        self.st.power_supply_kind = "ch341"
        self.st._automatic_command_generation = self.st.command_safety.token()
        self.enterContext(patch.object(self.st, "set_output"))
        self.common = PowerStabilityDetector(ophir_1500w=True)
        self.st.automatic.currents = (2., 4.)
        times = []
        self.supply.set_current.side_effect = lambda amps: times.append(self.now)

        def on_save(*args, **kwargs):
            if self.queue.call_count == 1:
                spike = self.frame + 4
                self.trace = lambda i: 21. if i == spike else 20.
                self.first_saved = self.now

        self.queue.side_effect = on_save
        self.run_plan()
        self.assertEqual(self.st.automatic_terminal_outcome, "succeeded", self.st.automatic_terminal_reason)
        self.assertEqual(self.supply.set_current.call_args_list, [call(2.), call(4.)])
        self.assertGreaterEqual(times[1]-self.first_saved, 7.)
        self.assertEqual(self.supply.read_output_voltage.call_count, 2)
        self.assertEqual(self.queue.call_count, 2)

    def test_1500w_reconfirmation_uses_remaining_budget(self):
        self.common = PowerStabilityDetector(ophir_1500w=True)
        self.st.automatic.settings = replace(self.st.automatic.settings, point_timeout_s=13.)
        self.run_first()
        saved = self.now
        self.trace = lambda i: 21. if i % 2 else 20.
        self.advance(.15)
        with self.assertRaisesRegex(PowerAdvanceBlocked, "重新判稳超时"):
            self.step()
        self.assertLess(self.now-saved, 6.1)
        self.assertEqual(self.supply.set_current.call_count, 2)
        self.queue.assert_called_once()

    def test_1500w_ordinary_hold_excludes_swings_and_preserves_progress(self):
        self.st.power_supply_kind = "ch341"
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 80.2
        paused = []

        def wait(seconds):
            if 110. <= self.now < 111. or 112. <= self.now < 113.:
                if self.st.latest_power.review_reason == "swing":
                    status = self.st.backend.snapshot({"view": "automatic"})["automaticTest"]["stability"]
                    paused.append((status.get("holdPaused"), status["holdElapsedS"]))
                    self.assertFalse(status["powerStable"])
                    self.supply.read_output_voltage.assert_not_called()
                with patch("combined_test.power_plateau.ophir_window_reason", return_value="swing"):
                    return self.advance(seconds)
            return self.advance(seconds)

        self.st._automatic_stop.wait.side_effect = wait
        self.run_first()
        self.assertTrue(paused)
        self.assertTrue(all(frozen and elapsed >= 2.8 for frozen, elapsed in paused))
        self.assertEqual(len(set(paused)), 2)
        self.assertGreaterEqual(self.now, 114.)
        self.assertLess(self.now, 115.)
        self.supply.read_output_voltage.assert_called_once()
        self.queue.assert_called_once()

    def test_1500w_repeated_oscillation_can_finish_ordinary_hold(self):
        self.st.power_supply_kind = "ch341"
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda i: round(80.2+.6*math.sin(2*math.pi*i/75), 1)
        self.run_first()
        self.assertGreater(self.now, 115.)
        self.assertLess(self.now, 220.)
        self.supply.read_output_voltage.assert_called_once()
        self.queue.assert_called_once()

    def test_swing_does_not_hide_a_wavelength_failure(self):
        st = self.st
        st.power_supply_kind = "ch341"
        st.automatic.settings = replace(st.automatic.settings, use_spectrometer=True)
        st.automatic.set_state(AutomaticTestState.WAITING_STABLE)
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 80.2
        generation, revision = st._begin_automatic_measurement_window(1.)
        self.advance(11.)
        st.spectrometer_reader = MagicMock(is_ready=True)
        st.latest_spectrum = MagicMock(saturation=None)
        st.spectrum_revision = revision + 1
        st.latest_wavelength_stable = True
        st.latest_spectrum_received_monotonic_s = self.now
        start = self.now

        def wait(seconds):
            age = self.now - start
            st.latest_spectrum_received_monotonic_s = self.now
            st.latest_wavelength_stable = not 3.5 <= age < 3.8
            if 3. <= age < 4.:
                with patch("combined_test.power_plateau.ophir_window_reason", return_value="swing"):
                    return self.advance(seconds)
            return self.advance(seconds)

        st._automatic_stop.wait.side_effect = wait
        st._wait_for_automatic_stable_hold(st.automatic.settings, 1., 0, generation, revision)
        self.assertGreaterEqual(self.now - start, 9.)

    def test_1500w_swing_cannot_extend_timeout_or_trigger_voltage(self):
        self.st.power_supply_kind = "ch341"
        self.st.automatic.settings = replace(self.st.automatic.settings, point_timeout_s=18.)
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 80.2

        def wait(seconds):
            if self.now >= 111.:
                with patch("combined_test.power_plateau.ophir_window_reason", return_value="swing"):
                    return self.advance(seconds)
            return self.advance(seconds)

        self.st._automatic_stop.wait.side_effect = wait
        with self.assertRaises(TimeoutError):
            self.run_first()
        self.assertAlmostEqual(self.now, 118.)
        self.supply.read_output_voltage.assert_not_called()
        self.queue.assert_not_called()

    def test_1500w_single_final_point_keeps_three_seconds_and_finishes_at_five(self):
        self.st.power_supply_kind = "ch341"
        self.st.automatic.currents = (1.,)
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 80.2

        frozen = []

        def wait(seconds):
            if 110. <= self.now < 111.:
                if self.st.latest_power.review_reason == "swing":
                    status = self.st.backend.snapshot({"view": "automatic"})["automaticTest"]["stability"]
                    self.assertTrue(status["holdPaused"])
                    self.assertEqual(status["holdRequiredS"], 5.)
                    frozen.append(status["holdElapsedS"])
                with patch("combined_test.power_plateau.ophir_window_reason", return_value="swing"):
                    return self.advance(seconds)
            return self.advance(seconds)

        self.st._automatic_stop.wait.side_effect = wait
        self.run_first()
        self.assertEqual(len(set(frozen)), 1)
        self.assertGreaterEqual(frozen[0], 2.8)
        self.assertGreaterEqual(self.now, 113.)
        self.assertLess(self.now, 114.)
        self.supply.read_output_voltage.assert_called_once()
        self.queue.assert_called_once()

    def test_1500w_hold_cannot_bridge_a_rejected_frame_between_polls(self):
        self.st.power_supply_kind = "ch341"
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 80.2
        real_wait = self.advance
        rejected_at = []

        def wait(seconds):
            if not rejected_at and self.st.automatic_stable_hold_elapsed_s >= 4.:
                # Deliver both the failed and recovered frames before the
                # automatic thread can observe either one.
                with patch.object(self.common, "_ophir_sustained_drift", return_value=True):
                    real_wait(.08)
                self.assertFalse(self.st.latest_power.stable)
                rejected_at.append(self.now)
                real_wait(.08)
                self.assertTrue(self.st.latest_power.stable)
                return False
            return real_wait(seconds)

        self.st._automatic_stop.wait.side_effect = wait
        self.run_first()
        self.assertGreaterEqual(self.now - rejected_at[0], 5.)
        self.queue.assert_called_once()

    def test_1500w_new_rolling_pass_cannot_immediately_authorize_next_current(self):
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 80.2
        self.run_first()
        with patch.object(self.common, "_ophir_sustained_drift", return_value=True):
            self.advance(.08)
        self.assertFalse(self.st.latest_power.stable)
        lost_at = self.st.latest_power.meter_time_s
        self.advance(.08)
        self.assertTrue(self.st.latest_power.stable)
        self.st.automatic.current_index = 1
        self.st.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
        self.advance(2.)
        self.assertEqual(self.review()["phase"], "drift")
        self.assertEqual(self.review()["requiredS"], 5.)
        self.assertAlmostEqual(self.review()["elapsedS"], 2., delta=.2)
        self.step()
        self.assertGreaterEqual(self.st.latest_power.meter_time_s - lost_at, 5.-1e-9)
        self.assertLess(self.st.latest_power.meter_time_s - lost_at, 5.2)
        self.queue.assert_called_once()

    def test_1500w_interruption_cannot_recover_by_receiving_more_frames(self):
        self.common = PowerStabilityDetector(ophir_1500w=True)
        self.run_first()
        self.connection += 1
        self.advance(11.)
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        self.assertEqual(self.supply.set_current.call_count, 2)

    def test_1500w_jump_progress_and_disconnect_during_recovery(self):
        self.common = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        self.trace = lambda _: 80.2
        self.run_first()
        st = self.st
        st.automatic.current_index = 1
        st.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
        self.trace = lambda _: 81.2
        self.advance(.08)
        self.assertEqual(self.review()["phase"], "jump")
        self.trace = lambda _: 80.2
        self.advance(3.)
        self.assertEqual(self.review()["phase"], "jump")
        self.assertLess(self.review()["elapsedS"], 3.)
        self.assertFalse(st._advance_ready(st._power_point, automatic=True))
        self.connection += 1
        self.advance(.1)
        self.assertEqual(self.review()["phase"], "interrupted")
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        self.assertEqual(self.supply.set_current.call_count, 2)

    def test_other_ophir_does_not_show_review_or_retry_after_loss(self):
        self.run_first()
        st = self.st
        st.automatic.current_index = 1
        st.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
        self.trace = lambda _: 21.
        self.advance(.1)
        self.assertIsNone(self.review())
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        self.assertEqual(self.supply.set_current.call_count, 2)

    def test_1500w_stop_while_reconfirming_blocks_write(self):
        self.common = PowerStabilityDetector(ophir_1500w=True)
        self.run_first()
        self.trace = lambda _: 21.
        self.advance(.15)
        self.st._automatic_stop.wait.side_effect = lambda _: self.st._automatic_stop.set() or True
        with self.assertRaises(PowerAdvanceBlocked):
            self.step()
        self.assertEqual(self.supply.set_current.call_count, 2)

    def test_1500w_sampling_gap_during_reconfirmation_aborts_plan(self):
        self.common = PowerStabilityDetector(ophir_1500w=True)
        def disturb(*args, **kwargs):
            self.trace = lambda _: 21.
            self.advance(.15)
            self.st._automatic_stop.wait.side_effect = self.skip_frames

        self.queue.side_effect = disturb
        self.run_plan()
        self.assertEqual(self.st.automatic_terminal_outcome, "aborted_shutdown_confirmed")
        self.assertIn("采样中断", self.st.automatic_terminal_reason)
        self.queue.assert_called_once()
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])

    def skip_frames(self, duration):
        self.frame += 6
        return self.advance(.5)

    def test_entire_plan_restarts_observation_for_the_second_current(self):
        self.run_plan()
        self.assertEqual(self.st.automatic_terminal_outcome, "succeeded", self.st.automatic_terminal_reason)
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.), call(1.5)])
        self.assertEqual(self.supply.read_output_voltage.call_count, 2)
        self.assertEqual(self.queue.call_count, 2)
        self.assertGreater(self.now, 120.)

    def test_entire_plan_loss_after_recording_aborts_and_requests_shutdown(self):
        def lose_plateau(*args, **kwargs):
            self.trace = lambda _: 20.5
            self.advance(.1)

        self.queue.side_effect = lose_plateau
        self.run_plan()
        self.assertEqual(self.st.automatic_terminal_outcome, "aborted_shutdown_confirmed")
        self.assertIn("取消升流", self.st.automatic_terminal_reason)
        self.assertEqual(self.supply.set_current.call_args_list, [call(.5), call(1.)])
        self.queue.assert_called_once()
