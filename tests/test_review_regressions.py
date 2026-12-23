"""Focused regressions for automatic shutdown, acquisition windows and record units."""
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from openpyxl import Workbook

from combined_test.automation import (
    AutomaticCurrentPoint, AutomaticTestSettings, AutomaticTestState as State,
    build_test_currents, build_test_dwells,
)
from combined_test.data_browser import inspect_data_record
from combined_test.excel_export import ExcelTestRecord
from combined_test.models import PowerMeterReading
from combined_test.record_store import AttemptValidity, SessionRecordStore
from combined_test.shipping_report import inspect_shipping_workbook
from combined_test.spectrum_math import calculate_centroid, calculate_stats
from tauri_bridge.export_queue import ExportTask
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tauri_bridge.station_support import AutomaticPointQualityError


class RuntimeRegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.backend = HeadlessBackend(JsonSettings(Path(self.root.name) / "settings.json"))
        self.addCleanup(self.backend.export_worker.graceful_stop, 2)
        self.st = self.backend.runtime
        self.st.power_supply_kind = "tdk"
        self.supply = MagicMock()
        self.supply.read_output_current.return_value = 0.0
        self.st.power_supply_controller = self.supply

    def pause_at_current(self, timeout):
        st = self.st
        st.automatic.settings = AutomaticTestSettings(
            use_spectrometer=False, pause_ramp_down_timeout_s=timeout,
            ramp_down_interval_s=0.0,
        )
        st.automatic.state = State.WAITING_STABLE
        st.active_current_a = 5
        st._on_power_reading(PowerMeterReading(0, 10, True, 0, 5, 10))
        st._request_automatic_point_retry(AttemptValidity.SATURATED, "mock saturation", hold_current=True)

    def trigger_power_drop(self):
        for t in (5, 5.1):
            self.st._on_power_reading(PowerMeterReading(t, 4, False, 0, 0, 4))
        self.assertFalse(self.st._automatic_stop.is_set())
        self.assertEqual(self.supply.method_calls, [])
        self.st._on_power_reading(PowerMeterReading(5.2, 4, False, 0, 0, 4))
        self.st._emergency_ramp_thread.join(4)
        self.assertFalse(self.st._emergency_ramp_thread.is_alive())

    def test_saturation_retains_current_but_drop_still_shuts_output_off(self):
        self.pause_at_current(30)
        self.assertEqual(self.st.automatic.state, State.PAUSED)
        self.assertIsNotNone(self.st.automatic_pause_deadline_at_utc)
        self.trigger_power_drop()
        self.assertTrue(self.st.shutdown_confirmed)
        self.assertEqual(self.supply.method_calls, [
            call.set_output_enabled(False), call.set_output_current(0.0), call.read_output_current(),
        ])

    def start_aging_hold(self, kind="az"):
        st = self.st
        st.power_supply_kind = kind
        st.configuration.update(powerSupplyKind=kind, selectedScriptId="timed-aging")
        st.automatic.settings = AutomaticTestSettings(
            aging_record_times_s=(0, 60), ramp_down_step_a=0.5, ramp_down_interval_s=0.0,
        )
        st.automatic.state = State.WAITING_VOLTAGE
        st.active_current_a = 6
        st._on_power_reading(PowerMeterReading(0, 10, True, 0, 5, 10))

    def test_aging_drop_closes_before_zero_and_cleanup_does_not_repeat(self):
        self.start_aging_hold()
        self.trigger_power_drop()
        self.st.safe_ramp_down()  # automatic worker unwinding after the stop
        self.assertTrue(self.st.shutdown_confirmed)
        self.assertEqual(self.supply.method_calls, [
            call.set_output_enabled(False), call.set_output_current(0.0), call.read_output_current(),
        ])
        self.st.automatic.complete()
        # The operator can use manual controls before selecting the next product.
        self.st._clear_shutdown_result()
        self.st.active_current_a = 1.0
        self.supply.reset_mock()
        self.st.safe_manual_power_down()
        self.assertEqual(self.supply.set_output_current.call_args_list, [call(0.5), call(0.0)])
        self.st.prepare_next_device()
        self.assertFalse(self.st.power_drop_protection.tripped)

    def test_drop_at_final_automatic_point_does_not_report_success(self):
        st = self.st
        st.automatic.start(AutomaticTestSettings(use_spectrometer=False, target_current_a=1),
                           power_meter_ready=True, spectrum_meter_ready=False)
        st.record_store = MagicMock()

        def save_point(*_):
            st.automatic.state = State.SAVING_POINT
            st.active_current_a = 1.0
            st._on_power_reading(PowerMeterReading(0, 10, True, 0, 5, 10))
            self.trigger_power_drop()

        with patch.object(st, "_run_automatic_point", side_effect=save_point), \
                patch.object(st, "_queue_automatic_export"):
            st._run_automatic()
        self.assertEqual(st.automatic_terminal_outcome, "aborted_shutdown_confirmed")
        self.assertIn("下降", st.automatic_terminal_reason)
        self.assertEqual(self.supply.method_calls, [
            call.set_output_enabled(False), call.set_output_current(0.0), call.read_output_current(),
        ])

    def test_drop_without_supply_remains_unconfirmed(self):
        self.start_aging_hold()
        self.st.power_supply_controller = None
        self.trigger_power_drop()
        self.assertFalse(self.st.shutdown_confirmed)
        self.st.automatic.complete()
        with self.assertRaisesRegex(RuntimeError, "电源连接丢失"):
            self.st.safe_ramp_down()
        self.assertFalse(self.st.shutdown_confirmed)

    def test_aging_drop_off_failure_retries_off_without_ramp(self):
        self.start_aging_hold()
        self.supply.set_output_enabled.side_effect = [OSError("OFF failed"), None]
        self.trigger_power_drop()
        self.assertFalse(self.st.shutdown_confirmed)
        self.assertEqual(self.supply.method_calls, [call.set_output_enabled(False)])
        self.st.safe_ramp_down()
        self.assertTrue(self.st.shutdown_confirmed)
        self.assertEqual(self.supply.method_calls, [
            call.set_output_enabled(False), call.set_output_enabled(False),
            call.set_output_current(0.0), call.read_output_current(),
        ])

    def test_aging_drop_lpower_off_then_readback_without_current_writes(self):
        self.start_aging_hold("ch341")
        self.supply.read_output_current.side_effect = [0.2, 0.15]
        self.trigger_power_drop()
        self.assertFalse(self.st.shutdown_confirmed)
        self.assertEqual(self.st.shutdown_measured_current_a, 0.15)
        self.assertEqual(self.supply.method_calls, [
            call.set_output_enabled(False), call.read_output_current(), call.read_output_current(),
        ])

    def test_saturation_timeout_wins_over_inflight_resume(self):
        self.pause_at_current(0.05)
        self.st.automatic_pause_actions = ("recover_power_meter",)
        def wait_for_stop(*args, **kwargs):
            self.assertTrue(self.st._automatic_stop.wait(2))
        with patch.object(self.st, "start_power_meter", side_effect=wait_for_stop):
            with self.assertRaisesRegex(RuntimeError, "不能恢复"):
                self.st.resume_automatic("recover_power_meter")
        # Wait for hardware acknowledgement, not merely the stop event.
        self.assertTrue(self.st._automatic_resume.wait(2))
        with self.st._automatic_pause_lock:
            thread = self.st._emergency_ramp_thread
        thread.join(2)
        self.assertTrue(self.st.shutdown_confirmed)
        self.supply.set_output_enabled.assert_called_once_with(False)

    def test_stop_while_waiting_for_retry_does_not_reenter_point(self):
        st = self.st
        st.automatic.start(AutomaticTestSettings(use_spectrometer=False, target_current_a=1),
                           power_meter_ready=True, spectrum_meter_ready=False)
        st.record_store = MagicMock()
        def stop_in_pause():
            self.assertEqual(st.automatic.state, State.PAUSED)
            st.request_emergency_stop()
            return None
        with patch.object(st, "_await_automatic_resume", side_effect=stop_in_pause), \
             patch.object(st, "_run_automatic_point", side_effect=[
                 AutomaticPointQualityError(AttemptValidity.SATURATED, "mock", hold_current=True),
                 AssertionError("reentered point while stopping"),
             ]) as point, patch.object(st, "_queue_automatic_export"):
            st._run_automatic()
        st._emergency_ramp_thread.join(2)
        point.assert_called_once()
        self.assertTrue(st.shutdown_confirmed)

    def test_zero_write_failure_at_zero_cached_current_always_attempts_off(self):
        for kind in ("tdk", "ru", "xfr"):
            with self.subTest(kind=kind):
                st = self.st
                st._clear_shutdown_result()
                st.active_current_a = 0
                st.power_supply_kind = kind
                self.supply.reset_mock()
                self.supply.set_output_current.side_effect = RuntimeError("zero write failed")
                with self.assertRaisesRegex(RuntimeError, "zero write failed"):
                    st.safe_ramp_down()
                self.supply.set_output_enabled.assert_called_once_with(False)
                self.supply.read_output_current.assert_called_once()
                self.assertFalse(st.shutdown_confirmed)
                self.assertTrue(st.shutdown_output_off_confirmed)
                with self.assertRaisesRegex(RuntimeError, "尚未确认"):
                    st.set_output({"enabled": True})
                self.supply.set_output_current.side_effect = None
                st.safe_ramp_down()
                self.assertTrue(st.shutdown_confirmed)

    def test_cancelled_shutdown_can_export_again_after_writer_drains(self):
        backend = self.backend
        worker = backend.export_worker
        first = threading.Event()
        release = threading.Event()
        done = threading.Event()
        def write(*args, **kwargs):
            first.set()
            self.assertTrue(release.wait(2))
            return args[0]
        task = ExportTask(Path(self.root.name) / "test.xlsx", [])
        with patch("tauri_bridge.export_queue.save_test_records", side_effect=write), \
             patch.object(backend, "_stop_all", side_effect=RuntimeError("mock shutdown failure")):
            self.assertTrue(worker.submit(task))
            self.assertTrue(first.wait(2))
            self.assertFalse(worker.drain(0))
            release.set()
            result = backend._shutdown()
            self.assertFalse(result["shutdownConfirmed"])
            self.assertTrue(result["exportsDrained"])
            task.callback = lambda path, error: done.set() if path and not error else None
            self.assertTrue(worker.submit(task))
            self.assertTrue(done.wait(2))


class DataRegressionTests(unittest.TestCase):
    def test_manual_attempt_ids_survive_reordering_rejection_and_save(self):
        with tempfile.TemporaryDirectory() as root:
            store = SessionRecordStore()
            store.begin_session(Path(root), "mock", datetime.now())
            store.record_invalid_attempt(5, AttemptValidity.TIMEOUT, "timeout")
            for current in (5, 2, 5):
                store.queue(ExcelTestRecord(current, 1, 2, .45, 976, 976, 1, .9, [], []))
                store.mark_saved(store.unsaved_records())
            attempts = store.list_attempts(store.current_session.session_id)
            self.assertEqual([(a.current_a, a.selected, a.attempt_no) for a in attempts],
                             [(5, False, 1), (5, False, 2), (2, True, 1), (5, True, 3)])
            self.assertEqual(attempts[0].point_id, attempts[-1].point_id)
            self.assertNotEqual(attempts[-1].point_id, attempts[2].point_id)
            self.assertEqual([r.current_a for r in store.snapshot()], [2, 5])

    def test_dwell_uses_same_centiamps_as_the_plan(self):
        for ramp in (True, False):
            settings = AutomaticTestSettings(
                initial_current_a=2, target_current_a=3, current_plan_mode="custom",
                custom_hold_ramp_enabled=ramp, custom_current_points=(AutomaticCurrentPoint(2.675, 10),),
            )
            plan = dict(zip(build_test_currents(settings), build_test_dwells(settings), strict=True))
            self.assertEqual(plan[2.68], 10)
            self.assertTrue(all(d == 0 for c, d in plan.items() if c != 2.68))

    def test_centroid_at_last_noisy_window_agrees_with_weighted_integral(self):
        x = list(range(20))
        y = [0] * 20
        y[8], y[16] = 3000, 1000
        expected = (8 * 3000 + 16 * 1000) / 4000
        self.assertEqual(calculate_centroid(x, y), expected)
        self.assertEqual(calculate_stats(x, y).centroid_nm, expected)

    def test_external_workbook_percent_headers_and_cell_formats(self):
        with tempfile.TemporaryDirectory() as root:
            for index, (header, value, fmt, percent) in enumerate((
                ("", .45, "General", 45), (" (%)", 45, "General", 45),
                (" (%)", .45, "General", .45), (" (%)", .45, "0.0%", 45),
                ("（％）", 45, '0.0"%"', 45),
            )):
                with self.subTest(header=header, value=value, fmt=fmt):
                    path = Path(root) / f"mock-{index}.xlsx"
                    book = Workbook()
                    sheet = book.active
                    sheet.append(["Current", "Voltage", "Power", "Efficiency" + header, "PIB" + header])
                    sheet.append([5, 10, 20, value, value])
                    for cell in (sheet["D2"], sheet["E2"]):
                        cell.number_format = fmt
                    book.save(path)
                    book.close()
                    browser = inspect_data_record({"path": str(path)})["points"][0]
                    report = inspect_shipping_workbook(path).points[0].suggestions()
                    for key in ("efficiencyPercent", "pibPercent"):
                        self.assertAlmostEqual(browser[key], percent)
                        self.assertAlmostEqual(report[key], percent)
