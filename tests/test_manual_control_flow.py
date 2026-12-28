"""Manual current/shutdown contracts, using fake controllers only."""

import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from combined_test.automation import AutomaticTestState
from combined_test.models import PowerMeterReading, SpectrumFrame, SpectrumSaturationResult
from combined_test.record_store import AttemptValidity
from combined_test.spectrum_math import SpectrumStats
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.service import SAFETY_TASK_METHODS
from tauri_bridge.settings import JsonSettings
from tauri_bridge.station_support import AutomaticPointQualityError
from tests.test_station_runtime import _FakeController


class ManualControlFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = HeadlessBackend(JsonSettings(Path(self.temp.name) / "settings.json"))
        self.addCleanup(self.backend.export_worker.graceful_stop, 2)
        self.station = self.backend.runtime
        burst = patch.object(self.station, "_start_tdk_voltage_read_burst")
        burst.start()
        self.addCleanup(burst.stop)
        self.controller = _FakeController()
        self.station.power_supply_controller = self.controller
        self.station.configuration.update({"sn": "MANUAL", "outputDir": self.temp.name})
        self.station.power_meter_reader = SimpleNamespace(
            is_ready=True, reset_stability_window=Mock(return_value=2), stop=Mock(), wait=Mock(),
        )

    def tdk(self):
        self.station.power_supply_kind = "tdk"
        self.station.configuration["powerSupplyKind"] = "tdk"

    def reading(self, stable=True, generation=2):
        return PowerMeterReading(
            elapsed_s=5.0, power_w=4.0, stable=stable, stable_span_w=0.02,
            stable_window_s=3.0, stable_median_w=4.0, stability_generation=generation,
        )

    def arm_capture(self):
        self.tdk()
        self.backend.dispatch("powerSupply.setCurrent", {"currentA": 2.0})
        with patch("tauri_bridge.station_runtime.threading.Thread") as worker:
            self.station._on_power_reading(self.reading())
        return worker.call_args.kwargs["target"]

    def test_ch341_wait_exposes_countdown_without_holding_snapshot_lock_and_writes_once(self):
        waiting, release = threading.Event(), threading.Event()
        self.station._last_power_supply_command_at = time.monotonic()
        errors = []

        def wait_for_slot(remaining):
            self.assertGreater(remaining, 0)
            waiting.set()
            self.assertTrue(release.wait(2))
            self.station._last_power_supply_command_at = None

        def apply():
            try:
                self.backend.dispatch("powerSupply.setCurrent", {"currentA": 3.0})
            except Exception as exc:
                errors.append(exc)

        with patch.object(self.station, "_wait_power_supply_command_interval", side_effect=wait_for_slot):
            worker = threading.Thread(target=apply, daemon=True)
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                state = self.backend.snapshot({"view": "manual"})["manualTest"]["currentCommand"]
                self.assertTrue(state["pending"])
                self.assertEqual(state["requestedCurrentA"], 3.0)
                self.assertGreater(state["remainingS"], 0)
                self.assertEqual(self.controller.writes, [])
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.controller.writes, [3.0])
        self.assertIsNone(self.station.manual_current_request_a)

    def test_safe_down_cancels_waiting_write_and_retains_connection_and_acquisition(self):
        waiting, release = threading.Event(), threading.Event()
        self.station._last_power_supply_command_at = time.monotonic()
        reader = self.station.power_meter_reader
        failures = []

        def wait_for_slot(_remaining):
            waiting.set()
            release.wait(2)

        def apply():
            try:
                self.backend.dispatch("powerSupply.setCurrent", {"currentA": 8.0})
            except Exception as exc:
                failures.append(str(exc))

        with patch.object(self.station, "_wait_power_supply_command_interval", side_effect=wait_for_slot):
            worker = threading.Thread(target=apply, daemon=True)
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                queued_generation = self.backend.capture_command_generation()
                self.station._last_power_supply_command_at = None
                response = self.backend.dispatch("powerSupply.safeRampDown", {})
                self.assertTrue(response["safety"]["shutdown"]["confirmed"])
                self.assertIs(self.station.power_supply_controller, self.controller)
                self.assertIs(self.station.power_meter_reader, reader)
                reader.stop.assert_not_called()
                with self.assertRaisesRegex(RuntimeError, "安全停止失效"):
                    self.backend.dispatch("powerSupply.setCurrent", {"currentA": 9.0}, command_generation=queued_generation)
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(failures), 1)
        self.assertNotIn(8.0, self.controller.writes)
        self.assertNotIn(9.0, self.controller.writes)
        self.assertEqual(self.station.active_current_a, 0)

    def test_tdk_safe_down_verifies_zero_and_keeps_readers_and_records(self):
        callback = self.arm_capture()
        with patch("tauri_bridge.station_runtime.time.sleep"):
            callback()
            self.station._on_power_reading(replace(self.reading(), elapsed_s=5.1, transaction_started_monotonic_s=time.monotonic()))
        records = self.station.record_store.snapshot()
        reader = self.station.power_meter_reader
        with patch("tauri_bridge.station_automatic.time.sleep"):
            response = self.backend.dispatch("powerSupply.safeRampDown", {})
        self.assertTrue(response["safety"]["shutdown"]["confirmed"])
        self.assertFalse(self.controller.output_enabled)
        self.assertIs(self.station.power_supply_controller, self.controller)
        self.assertIs(self.station.power_meter_reader, reader)
        self.assertEqual(self.station.record_store.snapshot(), records)
        self.assertEqual(len(records), 1)

    def test_failed_tdk_current_write_does_not_read_voltage(self):
        self.tdk()
        with patch.object(self.controller, "set_output_current", side_effect=RuntimeError("write failed")), \
             patch.object(self.controller, "read_output_voltage") as voltage:
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                self.backend.dispatch("powerSupply.setCurrent", {"currentA": 2.0})
            voltage.assert_not_called()
            self.station._start_tdk_voltage_read_burst.assert_not_called()

    def test_ch341_current_write_does_not_add_voltage_reads(self):
        with patch.object(self.controller, "read_output_voltage") as voltage:
            self.backend.dispatch("powerSupply.setCurrent", {"currentA": 2.0})
            voltage.assert_not_called()
            self.station._start_tdk_voltage_read_burst.assert_not_called()

    def test_tdk_failed_zero_confirmation_is_visible_and_can_be_retried(self):
        self.tdk()
        with patch.object(self.controller, "read_output_current", return_value=0.2):
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                self.backend.dispatch("powerSupply.safeRampDown", {})
        state = self.backend.snapshot({"view": "manual"})
        self.assertFalse(state["safety"]["shutdown"]["confirmed"])
        self.assertFalse(state["manualTest"]["currentCommand"]["stopping"])
        self.assertIs(self.station.power_supply_controller, self.controller)
        result = self.backend.dispatch("powerSupply.safeRampDown", {})
        self.assertTrue(result["safety"]["shutdown"]["confirmed"])

    def test_tdk_enable_still_zeros_and_confirms_before_output_on(self):
        self.tdk()
        events = []
        with patch.object(self.controller, "set_output_current", side_effect=lambda value: events.append(("current", value))), \
             patch.object(self.controller, "read_output_current", side_effect=lambda: events.append(("read",)) or 0.0), \
             patch.object(self.controller, "set_output_enabled", side_effect=lambda value: events.append(("output", value))):
            self.backend.dispatch("powerSupply.setOutput", {"enabled": True})
        self.assertEqual(events, [("current", 0.0), ("read",), ("output", True)])

    def test_safe_down_is_priority_routed_and_rejects_automatic_ownership(self):
        self.assertIn("powerSupply.safeRampDown", SAFETY_TASK_METHODS)
        self.station.automatic.state = AutomaticTestState.WAITING_STABLE
        with self.assertRaisesRegex(Exception, "硬件控制权"):
            self.backend.dispatch("powerSupply.safeRampDown", {})
        self.assertEqual(self.controller.writes, [])

    def test_invalid_manual_current_never_writes_or_leaves_a_pending_command(self):
        for current_a in (True, -1, 20.1, float("nan"), float("inf")):
            with self.subTest(current=current_a), self.assertRaises(ValueError):
                self.backend.dispatch("powerSupply.setCurrent", {"currentA": current_a})
            self.assertIsNone(self.station.manual_current_request_a)
        self.assertEqual(self.controller.writes, [])

    def test_manual_save_clears_chart_only_after_success_and_does_not_rearm_capture(self):
        self.arm_capture()
        self.station._record_manual_voltage_point(8.0)
        before = self.station.build_stable_snapshot()
        self.assertEqual(len(before), 1)
        since = dict(self.station.series_revisions)
        with patch.object(self.station, "_save_record_store", side_effect=OSError("locked")):
            with self.assertRaisesRegex(OSError, "locked"):
                self.backend.dispatch("manual.saveExcel", {})
        self.assertEqual(self.station.build_stable_snapshot(), before)
        self.assertEqual(len(self.station.record_store.unsaved_records()), 1)
        saved = self.backend.dispatch("manual.saveExcel", {"view": "manual", "since": since})
        self.assertEqual(saved["measurements"]["stable"], [])
        self.assertFalse(self.station.efficiency_points)
        self.assertEqual(self.station.series_revisions["power"], since["power"])
        self.station._record_manual_voltage_point(8.0)
        self.station._on_power_reading(self.reading(stable=False))
        self.assertIsNone(self.station.pending_manual_stable_current_a)
        self.assertEqual(self.station.build_stable_snapshot(), [])

    def test_manual_failed_retry_preserves_pending_and_only_finishes_once(self):
        from openpyxl import load_workbook

        self.arm_capture()
        self.station._record_manual_voltage_point(8.0)
        store = self.station.record_store
        with patch.object(self.station, "_save_record_store", side_effect=OSError("locked")):
            with self.assertRaisesRegex(OSError, "locked"):
                self.station.save_manual_records()
        pending = store.unsaved_records()
        ended = store.current_session.ended_at_utc
        with self.assertRaisesRegex(ValueError, "尚未保存成功"):
            self.station._ensure_manual_recording_session()
        self.assertEqual(store.unsaved_records(), pending)
        target = Path(self.station.save_manual_records()["outputPath"])
        self.assertEqual(store.current_session.ended_at_utc, ended)
        events = [json.loads(line)["type"] for line in store.journal_path.read_text().splitlines()]
        self.assertEqual(events.count("session_completed"), 1)
        self.assertEqual(events.count("excel_materialized"), 1)
        book = load_workbook(target)
        try:
            self.assertEqual(book["测试数据"]["A3"].value, 2.0)
        finally:
            book.close()
        with self.assertRaisesRegex(ValueError, "没有尚未保存"):
            self.station.save_manual_records()

    def test_manual_duplicate_save_does_not_submit_or_mark_twice(self):
        self.arm_capture()
        self.station._record_manual_voltage_point(8.0)
        original = self.station._save_record_store

        def overlapping_save():
            with self.assertRaisesRegex(ValueError, "正在保存"):
                self.station.save_manual_records()
            return original()

        with patch.object(self.station, "_save_record_store", side_effect=overlapping_save) as save:
            self.station.save_manual_records()
        save.assert_called_once()
        self.assertFalse(self.station.record_store.unsaved_records())

    def test_manual_retry_retargets_and_later_retest_gets_separate_file(self):
        from openpyxl import load_workbook

        self.arm_capture()
        self.station._record_manual_voltage_point(8.0)
        with patch.object(self.station, "_save_record_store", side_effect=OSError("locked")):
            with self.assertRaises(OSError):
                self.station.save_manual_records()
        old = self.station.record_store.workbook_path
        self.station.configuration.update(sn="CHANGED", station="A2")
        first = Path(self.station.save_manual_records()["outputPath"])
        self.assertFalse(old.exists())
        self.assertIn("CHANGED", first.parts)
        book = load_workbook(first)
        try:
            self.assertEqual(book["会话信息"]["B3"].value, "CHANGED")
            self.assertEqual(book["测试数据"]["C1"].value, "A2")
        finally:
            book.close()
        # A later manual session must never use the prior workbook as its data source.
        first.write_bytes(b"externally changed")
        self.station._queue_manual_point(2.0, 4.0, None, None, 9.0, 9.0)
        self.station._queue_manual_point(2.0, 5.0, None, None, 10.0, 10.0)
        self.station._queue_manual_point(1.0, 3.0, None, None, 8.0, 8.0)
        second = Path(self.station.save_manual_records()["outputPath"])
        self.assertNotEqual(second, first)
        self.assertEqual(first.read_bytes(), b"externally changed")
        book = load_workbook(second)
        try:
            sheet = book["测试数据"]
            self.assertEqual([sheet["A3"].value, sheet["A4"].value], [1, 2])
            self.assertEqual([sheet["B4"].value, sheet["C4"].value], [10, 5])
            self.assertEqual(len(self.station.record_store.list_attempts(
                self.station.record_store.current_session.session_id)), 3)
        finally:
            book.close()

    def test_manual_save_during_repeat_capture_prevents_rollback_to_saved_power(self):
        self.arm_capture()
        self.station._record_manual_voltage_point(8.0)
        self.arm_capture()
        self.backend.dispatch("manual.saveExcel", {})
        self.assertEqual(self.station.build_stable_snapshot(), [])
        self.station._on_power_reading(self.reading(stable=False))
        self.assertEqual(self.station.pending_manual_stable_current_a, 2.0)
        self.assertEqual(self.station.build_stable_snapshot(), [])

    def test_panel_readings_record_immediately_and_export_optional_voltage_and_source(self):
        from openpyxl import load_workbook

        self.station.power_supply_controller = None
        self.tdk()
        reader = self.station.power_meter_reader
        with patch.object(self.station, "_require_power_supply", side_effect=AssertionError("unexpected supply I/O")):
            for count, (current, voltage) in enumerate([(5.02, 8.0), (2.5, None)], start=1):
                self.station._on_power_reading(replace(self.reading(stable=False), stable_median_w=1.0))
                result = self.backend.dispatch("manual.capturePanelPoint", {"currentA": current, "voltageV": voltage})
                self.assertEqual(result["manualTest"]["capture"]["state"], "recorded")
                self.assertEqual(result["manualTest"]["pendingCount"], count)
                point = result["measurements"]["thermal"]["points"][-1]
                self.assertEqual(point["currentA"], current)
                self.assertEqual(point["voltageV"], voltage)
                self.assertIsNone(point["centroidNm"])
            reader.reset_stability_window.assert_not_called()
            saved = self.backend.dispatch("manual.saveExcel", {})
            self.assertEqual(saved["manualTest"]["pendingCount"], 0)
            self.assertEqual(saved["manualTest"]["exportStatus"], "completed")
            self.assertEqual(saved["measurements"]["stable"], [])
            self.assertNotIn("thermal", saved["measurements"])
            path = saved["outputPath"]
        self.assertEqual(self.station.active_current_a, 0)
        self.assertEqual(self.station.configuration["setCurrentA"], 0)
        book = load_workbook(path)
        self.addCleanup(book.close)
        sheet = book["测试数据"]
        self.assertEqual([cell.value for cell in sheet["A3":"D3"][0]], [2.5, None, 4, None])
        self.assertEqual([cell.value for cell in sheet["A4":"C4"][0]], [5.02, 8, 4])
        self.assertAlmostEqual(sheet["D4"].value, 4 / 5.02 / 8)
        self.assertIn("面板手录", sheet["A3"].comment.text)
        self.assertIn("面板手录", sheet["A4"].comment.text)
        self.assertIsNone(book["测量尝试"]["R2"].value)
        self.assertEqual(len(self.station.record_store.list_attempts(self.station.record_store.current_session.session_id)), 2)

    def test_panel_point_requires_fresh_complete_spectrum_and_rejects_saturation(self):
        self.station.power_supply_controller = None
        self.station.spectrometer_reader = SimpleNamespace(is_ready=True)
        self.station._on_power_reading(self.reading(stable=False))
        frame = SpectrumFrame([974, 975, 976, 977, 978], [10, 20, 50, 20, 10], None, peak_intensity=50)
        params = {"currentA": 5.02}
        for invalid_frame, received_at in [
            (None, None),
            (frame, time.monotonic() - 10),
            (replace(frame, integration_ready=False), time.monotonic()),
        ]:
            self.station.latest_spectrum = invalid_frame
            self.station.latest_spectrum_received_monotonic_s = received_at
            with self.assertRaisesRegex(ValueError, "实时光谱"):
                self.backend.dispatch("manual.capturePanelPoint", params)
            self.assertEqual(self.station.record_store.snapshot(), ())

        self.station.latest_spectrum_received_monotonic_s = time.monotonic()
        self.station.latest_spectrum = replace(frame, saturation=SpectrumSaturationResult(True, 50, 3))
        rejected = self.backend.dispatch("manual.capturePanelPoint", params)
        self.assertEqual(rejected["manualTest"]["capture"]["state"], "failed")
        self.assertEqual(self.station.record_store.snapshot(), ())

        self.station.latest_spectrum = replace(frame, wavelength=[450, 451, 452, 453, 454])
        rejected = self.backend.dispatch("manual.capturePanelPoint", params)
        self.assertEqual(rejected["manualTest"]["capture"]["state"], "failed")
        self.assertEqual(self.station.record_store.snapshot(), ())

        self.station.latest_spectrum = replace(frame, stats=SpectrumStats(976, 50, 975.9, 1.0))
        result = self.backend.dispatch("manual.capturePanelPoint", {**params, "voltageV": 4.2})
        self.assertEqual(result["manualTest"]["capture"]["state"], "recorded")
        point, = result["measurements"]["thermal"]["points"]
        self.assertEqual((point["centroidNm"], point["voltageV"]), (975.9, 4.2))
        record, = self.station.record_store.snapshot()
        self.assertEqual(record.wavelength, frame.wavelength)
        self.assertEqual(record.intensity, frame.intensity)

    def test_panel_point_rejects_invalid_parameters_and_missing_or_stale_power(self):
        cmd = "manual.capturePanelPoint"
        params = {"currentA": 21.23}
        with self.assertRaisesRegex(ValueError, "断开"):
            self.backend.dispatch(cmd, params)
        self.station.power_supply_controller = None
        for key in ["currentA", "voltageV"]:
            for bad in [True, 0, -1, "1", float("nan"), float("inf")]:
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    self.backend.dispatch(cmd, {**params, key: bad})
        self.station.automatic.state = AutomaticTestState.WAITING_STABLE
        with self.assertRaisesRegex(RuntimeError, "自动测试"):
            self.backend.dispatch(cmd, params)
        self.station.automatic.state = AutomaticTestState.IDLE
        self.station.power_meter_reader.is_ready = False
        with self.assertRaisesRegex(ValueError, "功率采集"):
            self.backend.dispatch(cmd, params)
        self.station.power_meter_reader.is_ready = True
        with self.assertRaisesRegex(ValueError, "实时功率读数"):
            self.backend.dispatch(cmd, params)
        self.station._on_power_reading(self.reading(stable=False))
        self.station.latest_power_received_monotonic_s = time.monotonic() - 10
        with self.assertRaisesRegex(ValueError, "实时功率读数"):
            self.backend.dispatch(cmd, params)
        self.station._on_power_reading(replace(self.reading(stable=False), power_w=float("nan")))
        with self.assertRaisesRegex(ValueError, "实时功率读数"):
            self.backend.dispatch(cmd, params)
        self.assertEqual(self.station.record_store.snapshot(), ())
        self.assertEqual(self.controller.writes, [])

    def test_tdk_stable_capture_reads_immediately_then_validates_and_records(self):
        callback = self.arm_capture()
        capture = self.backend.snapshot({"view": "manual"})["manualTest"]["capture"]
        self.assertEqual(capture["state"], "reading_voltage")
        self.assertIsNone(capture["remainingS"])
        stages = []
        original_validation = self.station._validate_automatic_spectrum

        def voltage():
            stages.append(self.station.manual_capture["state"])
            return 10.0

        def validate(frame):
            stages.append(self.station.manual_capture["state"])
            return original_validation(frame)

        with patch("tauri_bridge.station_runtime.time.sleep") as delay, \
             patch.object(self.controller, "read_output_voltage", side_effect=voltage), \
             patch.object(self.station, "_validate_automatic_spectrum", side_effect=validate):
            callback()
            self.assertFalse(self.station.record_store.snapshot())
            self.station._on_power_reading(replace(self.reading(), elapsed_s=5.1, transaction_started_monotonic_s=time.monotonic()))
        delay.assert_not_called()
        self.assertEqual(stages, ["reading_voltage", "validating"])
        self.assertEqual(self.station.manual_capture["state"], "recorded")
        record = self.station.record_store.snapshot()[0]
        self.assertEqual(record.current_a, 2.0)
        self.assertEqual(record.power_w, 4.0)
        # TDK voltage compensation remains in the existing record path.
        self.assertEqual(record.efficiency, 4.0 / 2.0 / record.voltage_v)

    def test_ch341_stable_capture_keeps_existing_delay(self):
        self.backend.dispatch("powerSupply.setCurrent", {"currentA": 2.0})
        with patch("tauri_bridge.station_runtime.threading.Thread") as worker:
            self.station._on_power_reading(self.reading())
        capture = self.backend.snapshot({"view": "manual"})["manualTest"]["capture"]
        self.assertEqual(capture["state"], "waiting_voltage")
        self.assertGreater(capture["remainingS"], 4.9)
        with patch("tauri_bridge.station_runtime.time.sleep") as delay, \
             patch.object(self.station, "_reserve_power_supply_command"), \
             patch.object(self.station, "_record_manual_voltage_point"):
            worker.call_args.kwargs["target"]()
        delay.assert_called_once_with(5.0)

    def test_changed_current_cancels_old_timer_and_explains_the_replacement(self):
        callback = self.arm_capture()
        self.backend.dispatch("powerSupply.setCurrent", {"currentA": 3.0})
        self.assertEqual(self.station.manual_capture["state"], "waiting_stable")
        self.assertIn("上一测试点已取消", self.station.manual_capture["detail"])
        with patch("tauri_bridge.station_runtime.time.sleep"), patch.object(self.controller, "read_output_voltage") as voltage:
            callback()
        voltage.assert_not_called()
        self.assertEqual(self.station.record_store.snapshot(), ())

    def test_safe_down_cancels_pending_voltage_capture(self):
        callback = self.arm_capture()
        with patch("tauri_bridge.station_automatic.time.sleep"):
            self.backend.dispatch("powerSupply.safeRampDown", {})
        self.assertEqual(self.station.manual_capture["state"], "cancelled")
        self.assertIn("安全下电", self.station.manual_capture["detail"])
        with patch("tauri_bridge.station_runtime.time.sleep"), patch.object(self.controller, "read_output_voltage") as voltage:
            callback()
        voltage.assert_not_called()
        self.assertEqual(self.station.record_store.snapshot(), ())

    def test_stability_interruption_reports_restarting_the_stability_window(self):
        self.arm_capture()
        self.station._on_power_reading(replace(self.reading(), stable=False, elapsed_s=5.1))
        self.assertEqual(self.station.manual_capture["state"], "waiting_stable")
        self.assertIn("稳定中断", self.station.manual_capture["detail"])

    def test_power_failure_cancels_unfinished_point(self):
        callback = self.arm_capture()
        self.station._on_power_failed("read timeout")
        self.assertEqual(self.station.manual_capture["state"], "cancelled")
        with patch("tauri_bridge.station_runtime.time.sleep"):
            callback()
        self.assertEqual(self.station.record_store.snapshot(), ())

    def test_spectrum_quality_failure_reports_why_point_was_not_recorded(self):
        callback = self.arm_capture()
        error = AutomaticPointQualityError(AttemptValidity.DEVICE_ERROR, "光谱饱和")
        with patch("tauri_bridge.station_runtime.time.sleep"), \
             patch.object(self.station, "_validate_automatic_spectrum", side_effect=error):
            callback()
            self.station._on_power_reading(replace(self.reading(), elapsed_s=5.1, transaction_started_monotonic_s=time.monotonic()))
        self.assertEqual(self.station.manual_capture["state"], "failed")
        self.assertIn("光谱饱和", self.station.manual_capture["detail"])
        self.assertEqual(self.station.record_store.snapshot(), ())


if __name__ == "__main__":
    unittest.main()
