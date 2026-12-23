"""A slow or failed worker must not hold up the other aging stations."""
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.process import BaseProcess
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tests.test_aging_lanes import simulated_worker


class AgingStartupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.backend = HeadlessBackend(JsonSettings(self.root / "settings.json"))
        self.addCleanup(self.backend.export_worker.graceful_stop)
        self.addCleanup(self.backend.aging.close)
        self.enterContext(patch("tauri_bridge.aging.serve", simulated_worker))

    def overview(self):
        return self.backend.dispatch("aging.overview", {})["lanes"]

    def wait_for(self, predicate):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            rows = self.overview()
            if predicate(rows):
                return rows
            time.sleep(.02)
        self.fail([(row["number"], row["fault"], bool(row["snapshot"])) for row in rows])

    def test_slow_first_spawn_does_not_block_refresh_commands_or_stop(self):
        entered, release = threading.Event(), threading.Event()
        starts = []
        start = BaseProcess.start

        def delayed(process):
            starts.append(process.name)
            if process.name == "aging-1":
                entered.set()
                if not release.wait(18):
                    raise TimeoutError("工位启动测试未释放")
            start(process)

        dispatch = self.backend.dispatch
        with patch.object(BaseProcess, "start", delayed), ThreadPoolExecutor(3) as executor:
            try:
                opening = executor.submit(dispatch, "aging.open", {})
                self.assertTrue(entered.wait(2))
                overview = executor.submit(self.overview)
                again = executor.submit(dispatch, "aging.open", {})
                for request in (opening, overview, again):
                    self.assertIsNotNone(request.result(timeout=1))
                for rows in (opening.result()["lanes"], overview.result(), again.result()["lanes"]):
                    self.assertEqual([row["number"] for row in rows], [1, 2, 3, 4])
                    self.assertIsNone(rows[0]["snapshot"])
                with self.assertRaisesRegex(ValueError, "未就绪"):
                    dispatch("aging.command", {"lane": 1, "action": "powerSupply.connect"})
                with self.assertRaisesRegex(ValueError, "未就绪"):
                    dispatch("aging.stop", {"lane": 1})

                rows = self.wait_for(lambda items: all(r["snapshot"] for r in items[1:]))
                self.assertIsNone(rows[0]["snapshot"])
                state = rows[1]["snapshot"]

                def command(action, **args):
                    return dispatch("aging.command", {"lane": 2, "action": action, "args": args,
                                    "generation": state["generation"], "runtimeId": state["backend"]["runtimeId"]})

                command("app.configure", powerSupplyKind="tdk", tdkResource="ASRL2::INSTR")
                self.assertTrue(command("powerSupply.connect")["devices"]["powerSupply"]["connected"])
                stopped = executor.submit(dispatch, "app.stopAll", {})
                stopped.result(timeout=3)
                self.assertTrue(self.overview()[1]["snapshot"]["safety"]["shutdown"]["confirmed"])
                self.assertIsNone(self.overview()[0]["snapshot"])
            finally:
                release.set()
            rows = self.wait_for(lambda items: all(r["snapshot"] for r in items))
            self.assertCountEqual(starts, [f"aging-{n}" for n in range(1, 5)])
            self.assertNotEqual(rows[1]["snapshot"]["generation"], state["generation"])

    def test_startup_error_is_local_and_retry_keeps_other_workers(self):
        start = BaseProcess.start

        def failing(process):
            if process.name == "aging-2":
                raise OSError("模拟启动失败")
            start(process)

        with patch.object(BaseProcess, "start", failing):
            self.backend.dispatch("aging.open", {})
            rows = self.wait_for(lambda items: items[1]["fault"] and all(
                r["snapshot"] for r in items if r["number"] != 2))
        self.assertIn("启动失败", rows[1]["fault"])
        self.assertIsNone(rows[1]["snapshot"])
        ids = {row["number"]: row["snapshot"]["backend"]["runtimeId"] for row in rows if row["snapshot"]}
        self.backend.dispatch("aging.open", {})
        rows = self.wait_for(lambda items: all(r["snapshot"] for r in items))
        self.assertFalse(rows[1]["fault"])
        for n, runtime_id in ids.items():
            self.assertEqual(rows[n - 1]["snapshot"]["backend"]["runtimeId"], runtime_id)

        # Once a worker could have owned hardware, losing it must still block
        # a confirmed shutdown. Opening the page cannot erase that evidence.
        self.backend.aging.lanes[1].lost()
        first = self.backend.dispatch("aging.open", {})["lanes"][0]
        self.assertIn("输出状态未知", first["fault"])
        self.assertEqual(first["snapshot"]["backend"]["runtimeId"], ids[1])
        self.assertFalse(self.backend.dispatch("app.shutdown", {})["shutdownConfirmed"])

    def test_close_during_spawn_reaps_late_worker(self):
        entered, release = threading.Event(), threading.Event()
        processes, errors = [], []
        start = BaseProcess.start

        def delayed(process):
            processes.append(process)
            if process.name == "aging-1":
                entered.set()
                if not release.wait(18):
                    raise TimeoutError("工位启动测试未释放")
            start(process)

        manager = self.backend.aging
        with (patch.object(BaseProcess, "start", delayed),
              patch.object(threading, "excepthook", errors.append),
              ThreadPoolExecutor(1) as executor):
            try:
                self.backend.dispatch("aging.open", {})
                self.assertTrue(entered.wait(2))
                self.wait_for(lambda rows: all(r["snapshot"] for r in rows[1:]))
                self.assertTrue(self.backend.dispatch("app.shutdown", {})["shutdownConfirmed"])
                closing = executor.submit(manager.close)
                self.wait_for(lambda _: manager.closed)
            finally:
                release.set()
            closing.result(timeout=7)
            self.assertEqual(len(processes), 4)
            self.assertTrue(all(p.exitcode == 0 for p in processes))
            self.assertFalse(errors)
