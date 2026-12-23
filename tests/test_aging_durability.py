"""Offline failure injection for the timed-aging storage and safety boundaries."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from openpyxl import load_workbook

from combined_test.aging_archive import AgingArchive, AgingTrend
from combined_test.automatic_samples import AutomaticSampleRecorder, AGING_QUEUE_SIZE
from combined_test.automation import AgingSchedule, AutomaticTestState
from combined_test.excel_export import save_aging_records
from combined_test.az_bus import _Bus
from tauri_bridge.az_bus_worker import WorkerAzBus
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tests import test_station_runtime
from tests.test_station_runtime import _FakeController


class AgingDurabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "run.aging.csv"

    def archive(self):
        settings = dict(agingSchedule=dict(durationMs=240000, intervalMs=60000, intervalUnit="min", durationUnit="min"),
                        powerSupplyKind="tdk", powerMeterResource="fake", powerMeterSerialNumber="fake",
                        softwareGain=1, targetCurrentA=1)
        session = dict(session_id="ABC", started_at_utc="2026-12-23", sn="=SAFE", station="1", settings=settings,
                       termination_reason="", ended_at_utc=None, shutdown_confirmed=False, workbook_path=self.root / "run.xlsx")
        from dataclasses import make_dataclass
        self.session = make_dataclass("Session", session)(**session)
        return AgingArchive.begin(self.root, self.session, self.path)

    def test_torn_or_missing_record_stops_at_last_complete_row(self):
        archive = self.archive()
        schedule = AgingSchedule(240000, 60000)
        for ending in (b"3,2", b"4,2\n", b"3,nan\n", b"2,4\n", b"3,\xff\n"):
            self.path.write_bytes("时间 (min),功率 (W)\n1,1.125\n2,1.25\n".encode() + ending)
            self.assertEqual(archive.inspect(schedule)["count"], 2)
            self.assertTrue(archive.warning)
        original = self.path.read_bytes()
        self.session.workbook_path.write_bytes(b"existing report")
        with self.assertRaises(PermissionError):
            archive.recover(schedule, MagicMock(side_effect=PermissionError("locked")))
        self.assertTrue(archive.marker.exists())
        report = archive.recover(schedule, save_aging_records)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.session.workbook_path.read_bytes(), b"existing report")
        wb = load_workbook(report, read_only=True)
        try:
            self.assertEqual(list(wb["老化记录"].values)[1:], [(1, 1.125), (2, 1.25)])
            self.assertEqual(dict(wb["测试条件"].values)["样品 SN"], "=SAFE")
            self.assertEqual(dict(wb["测试条件"].values)["下电确认"], "未确认")
        finally:
            wb.close()

    def test_changed_csv_is_never_silently_recreated_or_overwritten(self):
        for remove in (False, True):
            path = self.root / f"{remove}.csv"
            recorder = AutomaticSampleRecorder(path, aging_unit="min")
            recorder.write_aging(1., 3.)
            recorder.flush_now()
            if remove:
                path.unlink()
            else:
                path.write_bytes(b"changed")
            recorder.write_aging(2., 4.)
            with self.assertRaises(OSError):
                recorder.close()
            self.assertEqual(recorder.durable_count, 1)
            self.assertEqual(path.exists(), not remove)
            if not remove:
                self.assertEqual(path.read_bytes(), b"changed")

    def test_disk_full_preserves_bounded_tail_for_recovery(self):
        archive = self.archive()
        trend = AgingTrend()
        recorder = AutomaticSampleRecorder(self.path, aging_unit="min")
        trend.append(dict(elapsedMinutes=1., powerW=5.))
        recorder.write_aging(1., 5.)
        recorder.flush_now()
        with patch("combined_test.automatic_samples.os.fsync", side_effect=OSError("disk full")):
            trend.append(dict(elapsedMinutes=2., powerW=6.))
            recorder.write_aging(2., 6.)
            with self.assertRaisesRegex(OSError, "disk full"):
                recorder.close()
        self.assertEqual(recorder.durable_count, 1)
        archive.finish(self.session, trend, recorder.durable_count)
        self.assertEqual(list(archive.points(AgingSchedule(240000, 60000))), list(trend))

    def test_disk_failure_stops_the_station_and_salvages_the_sample(self):
        fixture = test_station_runtime.StationRuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        sync = os.fsync
        def injected_sync(fd):
            if threading.current_thread().name == "automatic-sample-csv-writer":
                raise OSError("simulated disk full")
            return sync(fd)
        with patch("combined_test.automatic_samples.os.fsync", side_effect=injected_sync):
            controller = fixture._run_timed_aging(schedule="0.01,0.02")
        st = fixture.backend.runtime
        self.assertFalse(controller.output_enabled)
        self.assertTrue(st.shutdown_confirmed)
        self.assertIn("simulated disk full", st.automatic_terminal_reason)
        self.assertEqual(st.automatic_terminal_outcome, "aborted_shutdown_confirmed")
        self.assertEqual(st.aging_recorder.durable_count, 0)
        self.assertEqual(st.export_status, "completed", st.export_error)
        wb = load_workbook(st.export_path, read_only=True)
        try:
            self.assertEqual(list(wb["老化记录"].values)[1:],
                             [(p["elapsedMinutes"], p["powerW"]) for p in st.aging_power_points])
        finally:
            wb.close()

    def test_unconfirmed_output_survives_app_restart_before_opening_aging_page(self):
        from combined_test.aging_archive import atomic_json
        atomic_json(self.root / "aging-2" / "output-uncertain.json",
                    dict(powerSupplyKind="tdk", tdkResource="ASRL2::INSTR", sn="INTERRUPTED"))
        backend = HeadlessBackend(JsonSettings(self.root / "settings.json"))
        self.addCleanup(backend.export_worker.graceful_stop)
        with self.assertRaisesRegex(ValueError, "占用"):
            backend.aging._check(0, {"ASRL2::INSTR"})
        backend.aging._check(0, {"ASRL3::INSTR"})
        self.assertFalse(backend.dispatch("app.shutdown", {})["shutdownConfirmed"])

    def test_blocked_writer_rejects_overflow_and_times_out(self):
        waiting, release = threading.Event(), threading.Event()
        def stall(fd):
            waiting.set()
            release.wait(5)
        recorder = AutomaticSampleRecorder(self.path, aging_unit="min")
        with patch("combined_test.automatic_samples.os.fsync", side_effect=stall):
            try:
                recorder.write_aging(1., 1.)
                self.assertTrue(waiting.wait(1))
                for i in range(AGING_QUEUE_SIZE):
                    recorder.write_aging(float(i + 2), 1.)
                with self.assertRaisesRegex(RuntimeError, "积压"):
                    recorder.write_aging(99., 1.)
                self.assertEqual(recorder.durable_count, 0)
                recorder._pending_since = time.monotonic() - 6
                with self.assertRaises(TimeoutError):
                    recorder.check_aging_writer()
            finally:
                release.set()
                recorder.close()
        self.assertEqual(recorder.durable_count, AGING_QUEUE_SIZE + 1)

    def test_trend_bounds_and_extrema(self):
        trend = AgingTrend()
        for i in range(20000):
            watts = -1 if i == 1234 else 999 if i == 9876 else 1
            trend.append(dict(elapsedMinutes=i, powerW=watts))
            self.assertLessEqual(len(trend), 600)
        self.assertEqual(trend.total, 20000)
        self.assertEqual((trend[0]["elapsedMinutes"], trend[-1]["elapsedMinutes"]), (0, 19999))
        self.assertEqual({p["powerW"] for p in trend}, {1, -1, 999})
        times = [p["elapsedMinutes"] for p in trend]
        self.assertEqual(times, sorted(set(times)))

    def test_ch341_write_uncertainty_only_rechecks_current(self):
        backend = HeadlessBackend(JsonSettings(self.root / "settings.json"))
        self.addCleanup(backend.export_worker.graceful_stop)
        st = backend.runtime
        st.configure({"powerSupplyKind": "ch341", "selectedScriptId": "timed-aging", "targetCurrentA": 2})
        st.automatic.start(st._automatic_settings(), power_meter_ready=True, spectrum_meter_ready=False)
        st.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
        supply = st.power_supply_controller = _FakeController()
        supply.set_current = MagicMock(side_effect=OSError("write failed"))
        with patch.object(st, "_power_supply_command_delay", return_value=0):
            for value in (1.9, 2.1, 1.89, float("nan"), OSError("lost")):
                supply.set_current.reset_mock()
                supply.read_output_current = MagicMock(side_effect=[value])
                if value in (1.9, 2.1):
                    st._set_automatic_current(2.)
                    self.assertEqual(st.latest_power_supply_output_current_a, value)
                else:
                    with self.assertRaisesRegex(RuntimeError, "复读"):
                        st._set_automatic_current(2.)
                supply.set_current.assert_called_once_with(2.)
                supply.read_output_current.assert_called_once()

    def test_hung_telemetry_never_assumes_off_or_writes_concurrently(self):
        backend = HeadlessBackend(JsonSettings(self.root / "settings.json"))
        self.addCleanup(backend.export_worker.graceful_stop)
        st = backend.runtime
        st.configure({"powerSupplyKind": "tdk", "selectedScriptId": "timed-aging", "targetCurrentA": 2})
        st.automatic.start(st._automatic_settings(), power_meter_ready=True, spectrum_meter_ready=False)
        supply = st.power_supply_controller = _FakeController()
        st.aging_communication_fault = "timeout"
        held, release = threading.Event(), threading.Event()
        def hang():
            with st._supply_io_lock:
                held.set()
                release.wait(8)
        worker = threading.Thread(target=hang)
        worker.start()
        try:
            self.assertTrue(held.wait(1))
            with self.assertRaisesRegex(TimeoutError, "输出状态未知"):
                st.safe_ramp_down()
            self.assertFalse(st.shutdown_confirmed)
            self.assertTrue(supply.output_enabled)
            self.assertFalse(supply.writes)
        finally:
            release.set()
            worker.join(1)
        st.safe_ramp_down()
        self.assertTrue(st.shutdown_confirmed)
        self.assertFalse(supply.output_enabled)

    def test_shared_bus_and_pipe_timeout_do_not_replay(self):
        bus = _Bus("ASRL1::INSTR", MagicMock())
        with patch("combined_test.az_bus.AZ_TURN_TIMEOUT_S", .01):
            with bus.turn(), self.assertRaises(TimeoutError):
                with bus.turn():
                    self.fail("overlapping transaction")
            with bus.turn():
                self.assertTrue(bus._active)
        pipe = MagicMock()
        pipe.poll.return_value = False
        with self.assertRaises(TimeoutError):
            WorkerAzBus(pipe)._call("exchange", 1)
        pipe.close.assert_called_once()
        pipe.send.assert_called_once()
        pipe.recv.assert_not_called()

