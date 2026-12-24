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
            power = raw * 1.022
            result = self.common.add_sample(stamp, power)
            self.st._on_power_reading(PowerMeterReading(
                stamp, power, result.stable, result.span_w, result.window_s, result.median_w,
                stability_generation=7, stability_percent=result.stability_percent,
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
