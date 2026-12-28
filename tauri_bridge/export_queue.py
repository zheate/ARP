"""Sequential background Excel export queue."""

from __future__ import annotations

import multiprocessing
import queue
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from combined_test.excel_export import ExcelTestRecord, save_test_records
from combined_test.runtime_logging import get_runtime_logger


_LOGGER = get_runtime_logger("station_export")


@dataclass
class ExportTask:
    target_path: Path
    records: list[ExcelTestRecord]
    callback: Callable[[str | None, Exception | None], None] | None = None
    session: Any | None = None
    attempts: tuple[Any, ...] = ()
    automatic_samples_path: Path | None = None


# Below 32 x 8192 samples, spawning a process dominates the queue overhead.
_PROCESS_PIXELS = 262_144
_PROCESS_IDLE_S = 60.0
_PROCESS_CSV_BYTES = 4 * 1024 * 1024


def _needs_process(task: ExportTask) -> bool:
    pixels = 0
    for record in task.records:
        # Don't consume one-shot iterators or try to pickle generators.
        if not hasattr(record.intensity, "__len__") or not hasattr(record.wavelength, "__len__"):
            return False
        pixels += len(record.intensity)
    if pixels >= _PROCESS_PIXELS:
        return True
    # A long hold can have few LIV points but many per-second spectrum rows.
    if task.automatic_samples_path is not None:
        try:
            return task.automatic_samples_path.stat().st_size >= _PROCESS_CSV_BYTES
        except OSError:
            # Leave file validation and error reporting to the writer.
            pass
    return False


class ExportQueueWorker:
    """Sequential worker for heavy Excel export operations."""

    _CAPACITY = 32

    def __init__(self) -> None:
        # Reserve one slot for shutdown. The consumer needs _state_lock
        # to finish a task, so the producer must never wait here for space.
        self._queue: queue.Queue[ExportTask | None] = queue.Queue(maxsize=self._CAPACITY + 1)
        self._thread: threading.Thread | None = None
        # Only the queue thread touches the process, including on shutdown.
        self._pool: ProcessPoolExecutor | None = None
        self._state_lock = threading.Lock()
        self._idle = threading.Condition(self._state_lock)
        self._outstanding = 0
        self._accepting = False
        self._sentinel_enqueued = False

    def start(self) -> None:
        with self._state_lock:
            if self._thread is None or not self._thread.is_alive():
                self._accepting = True
                self._sentinel_enqueued = False
                self._thread = threading.Thread(
                    target=self._run,
                    name="export-queue-worker",
                    daemon=True,
                )
                self._thread.start()

    def submit(self, task: ExportTask) -> bool:
        with self._state_lock:
            if not self._accepting or self._queue.qsize() >= self._CAPACITY:
                return False
            try:
                self._queue.put_nowait(task)
                self._outstanding += 1
                return True
            except queue.Full:
                return False

    def drain(self, timeout_s: float = 30.0) -> bool:
        """Wait for writers and callbacks without closing a cancellable window."""
        with self._idle:
            return self._idle.wait_for(lambda: self._outstanding == 0, timeout_s)

    def graceful_stop(self, timeout_s: float = 30.0) -> bool:
        """Stop accepting work, drain accepted tasks, and then stop the worker."""

        timeout = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout
        with self._state_lock:
            self._accepting = False
            if self._thread is not None and not self._sentinel_enqueued:
                self._queue.put_nowait(None)
                self._sentinel_enqueued = True
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        return thread is None or not thread.is_alive()

    def _close_pool(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)

    def _write_workbook(self, task: ExportTask) -> Path:
        options = dict(session=task.session, attempts=task.attempts,
                       automatic_samples_path=task.automatic_samples_path)
        if not _needs_process(task):
            return save_test_records(task.target_path, task.records, **options)

        # Never fork a live hardware session. Only workbook inputs cross the
        # boundary; acknowledgement and CSV cleanup remain in the parent.
        if self._pool is None:
            self._pool = ProcessPoolExecutor(
                max_workers=1, mp_context=multiprocessing.get_context("spawn"),
            )
        try:
            return self._pool.submit(
                save_test_records, task.target_path, task.records, **options,
            ).result()
        except BrokenProcessPool:
            # The file may already have been replaced. Never replay this save.
            self._close_pool()
            raise

    def _run(self) -> None:
        try:
            self._consume()
        finally:
            self._close_pool()

    def _consume(self) -> None:
        while True:
            try:
                task = self._queue.get(timeout=_PROCESS_IDLE_S if self._pool is not None else None)
            except queue.Empty:
                self._close_pool()
                continue
            if task is None:
                self._queue.task_done()
                break
            started_at = time.perf_counter()
            out_path: str | None = None
            error: Exception | None = None
            try:
                saved_path = self._write_workbook(task)
                out_path = str(saved_path)
                duration_ms = (time.perf_counter() - started_at) * 1000.0
                _LOGGER.info(
                    "Excel 导出完成 | path=%s | duration_ms=%.2f",
                    out_path,
                    duration_ms,
                )
            except Exception as exc:
                error = exc
                _LOGGER.exception("Excel 导出失败")
            finally:
                if task.callback is not None:
                    try:
                        task.callback(out_path, error)
                    except Exception:
                        _LOGGER.exception("Excel 导出回调失败")
                self._queue.task_done()
                with self._idle:
                    self._outstanding -= 1
                    self._idle.notify_all()
