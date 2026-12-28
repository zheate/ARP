"""Offline checks for workbook isolation, partial spectra and the live pipe."""
import io
import json
import struct
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures.process import BrokenProcessPool
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from combined_test.data_browser import inspect_data_record
from combined_test.data_library import DataLibrary
from combined_test.excel_export import ExcelTestRecord, save_test_records
from tauri_bridge.__main__ import _write_response
from tauri_bridge.export_queue import ExportQueueWorker, ExportTask
from tauri_bridge.service import BridgeService
from tests.test_data_browser import write_workbook


class PerformancePaths(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_shutdown_drains_full_queue_in_order(self):
        worker = ExportQueueWorker()
        entered, release = threading.Event(), threading.Event()
        saved = []

        def write(task):
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            saved.append(task.target_path)
            return task.target_path

        paths = [self.root / f"{n}.xlsx" for n in range(33)]
        with patch.object(worker, "_write_workbook", side_effect=write):
            worker.start()
            try:
                self.assertTrue(worker.submit(ExportTask(paths[0], [])))
                self.assertTrue(entered.wait(2))
                for path in paths[1:]:
                    self.assertTrue(worker.submit(ExportTask(path, [])))
                self.assertFalse(worker.submit(ExportTask(paths[0], [])))
                self.assertFalse(worker.graceful_stop(0))
                # No additional shutdown call should be needed to stop the worker.
                thread = worker._thread
            finally:
                release.set()
            self.assertTrue(worker.drain(3))
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(worker.graceful_stop(2))
            self.assertEqual(saved, paths)

    def test_four_curves_save_without_spawning_and_iterators_are_not_consumed(self):
        worker = ExportQueueWorker()
        self.addCleanup(worker.graceful_stop)
        worker.start()
        target = self.root / "small.xlsx"
        record = ExcelTestRecord(1, 4, 3, .375, 976, 976, .4, .95,
                                 range(8192), range(8192))
        results = []
        with patch("tauri_bridge.export_queue.ProcessPoolExecutor") as pool:
            for rows in ([replace(record, current_a=i) for i in range(1, 5)],
                         [replace(record, intensity=iter(range(8192)))]):
                self.assertTrue(worker.submit(ExportTask(target, rows, lambda p, e: results.append((p, e)))))
                self.assertTrue(worker.drain(10))
            pool.assert_not_called()
        self.assertEqual(results, [(str(target), None)] * 2)

    def test_large_csv_reuses_process_and_releases_it_when_idle(self):
        worker = ExportQueueWorker()
        self.addCleanup(worker.graceful_stop)
        target = self.root / "long-hold.xlsx"
        csv = self.root / "samples.csv"
        with csv.open("wb") as output:
            output.truncate(4 * 1024 * 1024)
        closed = threading.Event()
        with patch("tauri_bridge.export_queue._PROCESS_IDLE_S", .05), \
             patch("tauri_bridge.export_queue.ProcessPoolExecutor") as factory:
            pool = factory.return_value
            pool.submit.return_value.result.return_value = target
            pool.shutdown.side_effect = lambda **kw: closed.set()
            worker.start()
            for _ in range(2):
                self.assertTrue(worker.submit(ExportTask(target, [], automatic_samples_path=csv)))
            self.assertTrue(worker.drain(3))
            self.assertTrue(closed.wait(3))
            factory.assert_called_once()
            self.assertEqual(pool.submit.call_count, 2)
            self.assertTrue(worker.graceful_stop(2))
            pool.shutdown.assert_called_once_with(wait=True)

    @patch("tauri_bridge.export_queue._PROCESS_PIXELS", 0)
    def test_crashed_process_is_discarded_without_replaying_save(self):
        target = self.root / "failed.xlsx"
        failed, next_pool = Mock(), Mock()
        failed.submit.return_value.result.side_effect = BrokenProcessPool("lost worker")
        next_pool.submit.return_value.result.return_value = target
        results = []
        worker = ExportQueueWorker()
        self.addCleanup(worker.graceful_stop)
        with patch("tauri_bridge.export_queue.ProcessPoolExecutor", side_effect=[failed, next_pool]):
            worker.start()
            for _ in range(2):
                self.assertTrue(worker.submit(ExportTask(target, [], lambda p, e: results.append((p, e)))))
            self.assertTrue(worker.graceful_stop(3))
        self.assertEqual(len(results), 2)
        self.assertIsInstance(results[0][1], BrokenProcessPool)
        self.assertEqual(results[1], (str(target), None))
        for pool in (failed, next_pool):
            pool.submit.assert_called_once()
            pool.shutdown.assert_called_once_with(wait=True)

    @patch("tauri_bridge.export_queue._PROCESS_PIXELS", 32_768)
    def test_process_failure_preserves_target_and_next_export_succeeds(self):
        worker = ExportQueueWorker()
        worker.start()
        self.addCleanup(worker.graceful_stop)
        target = self.root / "original.xlsx"
        target.write_bytes(b"original")
        results = []
        record = ExcelTestRecord(2, 4, 3, .375, 976, 976, .4, .95,
                                 [970 + i / 1000 for i in range(8192)], [i / 7 for i in range(8192)])
        records = [replace(record, current_a=i) for i in [4, 2, 3, 1]]

        def submit(rows):
            self.assertTrue(worker.submit(ExportTask(target, rows, lambda p, e: results.append((p, e)))))
            self.assertTrue(worker.drain(20))

        submit([replace(records[0], wavelength=[]), *records[1:]])
        self.assertIsInstance(results[0][1], ValueError)
        self.assertEqual(target.read_bytes(), b"original")
        submit(records)
        self.assertEqual(results[1], (str(target), None))
        reference = save_test_records(self.root / "reference.xlsx", records)
        with zipfile.ZipFile(target) as actual, zipfile.ZipFile(reference) as expected:
            self.assertEqual(actual.namelist(), expected.namelist())
            for name in expected.namelist():
                if name != "docProps/core.xml":  # workbook creation time
                    self.assertEqual(actual.read(name), expected.read(name))

    def test_selected_spectrum_preserves_duplicates_and_complete_float_values(self):
        lib = DataLibrary(self.root / "test.db")
        spectra = [{"currentA": a, "wavelengthNm": [970.5000000000001, 977.0],
                    "intensity": [-0.0, 1.2345678901234567]}
                   for a in [2, 2.0000004, 2.0000006, 4]]
        lib.save({"record": {"id": "a", "sn": "a", "station": "1", "timeMs": 42,
                              "flowStatus": "completed", "validPointCount": 4},
                  "spectra": spectra, "points": [], "attempts": [], "session": {}})
        for current, expected in [(2, spectra[:2]), (3, []), (4, spectra[-1:]), (None, spectra)]:
            result = lib.inspect("a", include_spectra=True, current=current)
            self.assertEqual(json.dumps(result["spectra"]), json.dumps(expected))
            self.assertNotIn("attempts", result)

    def test_excel_filter_does_not_trim_cached_full_record(self):
        path = self.root / "test.xlsx"
        write_workbook(path, extra_spectrum=True)
        params = {"path": str(path), "includeSpectra": True}
        self.assertEqual(inspect_data_record({**params, "spectrumCurrent": 4})["spectra"], [])
        full = inspect_data_record(params)["spectra"]
        self.assertEqual(len(full[0]["intensity"]), 500)
        self.assertEqual(inspect_data_record({**params, "spectrumCurrent": 2})["spectra"], full)

    def test_automatic_session_and_attempts_survive_process_boundary(self):
        from tauri_bridge.headless_backend import HeadlessBackend
        from tauri_bridge.settings import JsonSettings
        from datetime import datetime

        backend = HeadlessBackend(JsonSettings(self.root / "settings.json"))
        self.addCleanup(backend.export_worker.graceful_stop)
        station = backend.runtime
        store = station.record_store
        store.begin_session(self.root, "AUTO", datetime.now(), test_station="A", mode="automatic")
        store.queue(ExcelTestRecord(2, 4, 3, .375, 976, 976, .4, .95,
                                    [975, 976, 977], [10, 20, 11], test_station="A"))
        with patch("tauri_bridge.export_queue._PROCESS_PIXELS", 1):
            station._queue_automatic_export()
            self.assertTrue(backend.export_worker.drain(20))
        self.assertEqual(station.export_status, "completed", station.export_error)
        self.assertEqual(store.exported_currents, {2.0})
        self.assertTrue(store.workbook_path.is_file())

    def test_binary_frame_and_legacy_response_share_a_pipe(self):
        class ShortPipe(io.BytesIO):
            def write(self, data):
                return super().write(data[:113])

        values = [-0.0, 5e-324, 1.2345678901234567, 1e305] * 256
        grid = [970 + i / 100 for i in range(1024)]
        for cached in (False, True):
            spectrum = {"gridRevision": 9, "intensity": values}
            if not cached:
                spectrum["wavelengthNm"] = grid
            result = {"measurements": {"spectrum": spectrum}}
            service = BridgeService(SimpleNamespace(snapshot=lambda params: result))
            output = ShortPipe()
            request = {"v": 2, "method": "app.snapshot", "id": "live", "params": {"view": "manual"}}
            with patch("tauri_bridge.__main__._protocol_stdout", SimpleNamespace(buffer=output)):
                for transport in ("f64le", "json"):
                    request["params"]["spectrumTransport"] = transport
                    _write_response(service.handle_line(json.dumps(request)))
            output.seek(0)
            header = json.loads(output.readline())
            self.assertEqual(header["spectrumF64LE"], {"grid": not cached, "count": 1024})
            expected = values if cached else values + grid
            self.assertEqual(output.read(8 * len(expected)), struct.pack(f"<{len(expected)}d", *expected))
            self.assertEqual(json.loads(output.readline())["result"], result)
            self.assertEqual(output.read(), b"")
