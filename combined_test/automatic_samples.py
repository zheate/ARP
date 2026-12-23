"""Durable one-second samples produced by the automatic test workflow."""

from __future__ import annotations

import csv
import math
import os
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence, TextIO

from .runtime_logging import get_runtime_logger


_LOGGER = get_runtime_logger("automatic_samples")


AUTOMATIC_SAMPLE_INTERVAL_S = 1.0
AGING_QUEUE_SIZE = 64
AGING_UNIT_MINUTES = {"min": 1, "h": 60, "d": 1440}


def aging_result_header(unit: str) -> tuple[str, str]:
    return f"时间 ({unit})", "功率 (W)"


def aging_result_row(elapsed_minutes: float, power_w: float, unit: str) -> tuple[float, float]:
    """Use the same cumulative interval time in the live CSV and final workbook."""
    elapsed = elapsed_minutes / AGING_UNIT_MINUTES[unit]
    return (int(elapsed) if elapsed.is_integer() else elapsed), power_w


CSV_HEADER = (
    "sample_index",
    "timestamp",
    "point_index",
    "point_elapsed_s",
    "target_current_a",
    "output_current_a",
    "output_voltage_raw_v",
    "output_voltage_v",
    "optical_power_w",
    "electrical_power_w",
    "efficiency_percent",
    "peak_wavelength_nm",
    "centroid_nm",
    "fwhm_nm",
    "pib",
    "spectrum_point_count",
    "spectrum_wavelengths_nm",
    "spectrum_intensities",
    "error",
)


def _format_number(value: float | None) -> str:
    if value is None or not math.isfinite(float(value)):
        return ""
    return f"{float(value):.12g}"


def _format_spectrum(values: Sequence[float]) -> str:
    return ";".join(_format_number(value) for value in values)


@dataclass(frozen=True)
class AutomaticSecondSample:
    point_index: int
    point_elapsed_s: float
    target_current_a: float
    output_current_a: float | None
    output_voltage_raw_v: float | None
    output_voltage_v: float | None
    optical_power_w: float | None
    peak_wavelength_nm: float | None = None
    centroid_nm: float | None = None
    fwhm_nm: float | None = None
    pib: float | None = None
    spectrum_wavelengths_nm: tuple[float, ...] = ()
    spectrum_intensities: tuple[float, ...] = ()
    error: str = ""


def automatic_sample_path(workbook_path: Path) -> Path:
    target = Path(workbook_path)
    return target.with_name(f"{target.stem}_1s_samples.csv")


class AutomaticSampleRecorder:
    """Line-buffered recorder.

    Path mode (``file=None``) appends rows through a background writer
    thread fed by a queue, so the automatic test GUI thread never waits on
    disk I/O. Injected-file mode stays synchronous so tests can assert row
    contents immediately. Row order is preserved in both modes.
    """

    def __init__(self, path: Path, file: TextIO | None = None, *, aging_unit: str | None = None) -> None:
        self._aging_unit = aging_unit
        header = aging_result_header(aging_unit) if aging_unit else CSV_HEADER
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = file
        self._sample_index = 0
        self._queue: queue.Queue[tuple[Any, ...] | None] | None = None
        self._queue_lock = threading.Lock()
        self._writer_thread: threading.Thread | None = None
        self._writer_failed = False
        self.durable_count = 0
        self._pending_since = None
        self._closing = threading.Event()
        self._write_error: Exception | None = None
        if self._file is None:
            with self.path.open("x" if aging_unit else "w", newline="", encoding="utf-8-sig") as output:
                csv.writer(output).writerow(header)
                if aging_unit:
                    output.flush()
                    self._expected_size = os.fstat(output.fileno()).st_size
            self._queue = queue.Queue(maxsize=AGING_QUEUE_SIZE if aging_unit else 0)
            self._writer_thread = threading.Thread(
                target=self._write_rows_loop,
                name="automatic-sample-csv-writer",
                daemon=True,
            )
            self._writer_thread.start()
        else:
            csv.writer(self._file).writerow(header)
            self._file.flush()

    def _mark_writer_failed(self, exc: Exception) -> None:
        """Record a fatal writer failure and account for every queued row.

        Must run under ``_queue_lock`` so no row can be queued after the
        drain and leave ``queue.join()`` in ``close()`` waiting forever.
        """
        self._write_error = exc
        self._writer_failed = True
        while True:
            try:
                row = self._queue.get_nowait()
            except queue.Empty:
                break
            if row is not None:
                try:
                    self._queue.task_done()
                except ValueError:
                    # The queue was already drained; nothing left to account.
                    pass

    def _write_rows_loop(self) -> None:
        try:
            # Probe append access when the worker starts so startup failures
            # are reported before callers can enqueue rows. Do not retain the
            # handle: on Windows flush_now() must also release the file lock.
            with self.path.open("r+" if self._aging_unit else "a", newline="", encoding="utf-8"):
                pass
        except Exception as exc:
            _LOGGER.exception("逐秒 CSV 追加文件打开失败")
            with self._queue_lock:
                self._mark_writer_failed(exc)
            return
        try:
            while True:
                if self._aging_unit:
                    try:
                        row = self._queue.get(timeout=0.1)
                    except queue.Empty:
                        if self._closing.is_set():
                            return
                        continue
                else:
                    row = self._queue.get()
                if row is None:
                    break
                try:
                    # Sampling is one row per second. Opening in the worker is
                    # cheap relative to that cadence and guarantees readers,
                    # exporters, and cleanup can access the file after a flush.
                    with self.path.open("r+" if self._aging_unit else "a", newline="", encoding="utf-8") as output:
                        if self._aging_unit and output.seek(0, os.SEEK_END) != self._expected_size:
                            raise OSError("老化 CSV 长度发生变化，停止写入并保留原文件")
                        writer = csv.writer(output)
                        writer.writerow(row)
                        output.flush()
                        if self._aging_unit:
                            os.fsync(output.fileno())
                            self._expected_size = os.fstat(output.fileno()).st_size
                    if self._aging_unit:
                        with self._queue_lock:
                            self.durable_count += 1
                            self._pending_since = time.monotonic() if not self._queue.empty() else None
                except Exception as exc:
                    _LOGGER.exception("逐秒 CSV 后台写入失败")
                    with self._queue_lock:
                        if self._aging_unit:
                            self._mark_writer_failed(exc)
                            return
                        self._write_error = exc
                finally:
                    self._queue.task_done()
        except Exception as exc:
            _LOGGER.exception("逐秒 CSV 后台写线程异常")
            with self._queue_lock:
                self._mark_writer_failed(exc)

    def _build_row(
        self,
        sample: AutomaticSecondSample,
        timestamp: str | None = None,
    ) -> tuple[Any, ...]:
        electrical_power_w = None
        efficiency_percent = None
        if sample.output_current_a is not None and sample.output_voltage_v is not None:
            electrical_power_w = sample.output_current_a * sample.output_voltage_v
            if electrical_power_w > 0.0 and sample.optical_power_w is not None:
                efficiency_percent = sample.optical_power_w / electrical_power_w * 100.0
        return (
            self._sample_index,
            timestamp or datetime.now().astimezone().isoformat(timespec="milliseconds"),
            sample.point_index,
            f"{sample.point_elapsed_s:.6f}",
            _format_number(sample.target_current_a),
            _format_number(sample.output_current_a),
            _format_number(sample.output_voltage_raw_v),
            _format_number(sample.output_voltage_v),
            _format_number(sample.optical_power_w),
            _format_number(electrical_power_w),
            _format_number(efficiency_percent),
            _format_number(sample.peak_wavelength_nm),
            _format_number(sample.centroid_nm),
            _format_number(sample.fwhm_nm),
            _format_number(sample.pib),
            len(sample.spectrum_wavelengths_nm),
            _format_spectrum(sample.spectrum_wavelengths_nm),
            _format_spectrum(sample.spectrum_intensities),
            sample.error,
        )

    def write(self, sample: AutomaticSecondSample, *, timestamp: str | None = None) -> None:
        self._enqueue(self._build_row(sample, timestamp))

    def write_aging(self, elapsed_minutes: float, power_w: float) -> None:
        if not self._aging_unit:
            raise ValueError("老化记录缺少时间单位")
        self.check_aging_writer()
        self._enqueue(aging_result_row(elapsed_minutes, power_w, self._aging_unit))

    def check_aging_writer(self) -> None:
        since = self._pending_since
        if since is not None and time.monotonic() - since >= 5:
            raise TimeoutError("老化记录连续 5 秒未写入硬盘")
        if self._write_error is not None:
            raise RuntimeError(f"老化记录写入失败：{self._write_error}") from self._write_error

    def _enqueue(self, row: tuple[Any, ...]) -> None:
        if self._queue is not None:
            with self._queue_lock:
                if self._writer_failed:
                    error = self._write_error
                    raise RuntimeError(
                        "逐秒 CSV 后台写线程已退出，样本未记录"
                    ) from error
                if self._aging_unit:
                    if self._closing.is_set():
                        raise RuntimeError("老化记录正在关闭")
                    if self._pending_since is None:
                        self._pending_since = time.monotonic()
                    try:
                        self._queue.put_nowait(row)
                    except queue.Full:
                        raise RuntimeError(f"老化记录积压达到 {AGING_QUEUE_SIZE} 条，停止测试") from None
                else:
                    self._queue.put(row)
        elif self._file is not None:
            csv.writer(self._file).writerow(row)
            self._file.flush()
        self._sample_index += 1

    def flush_now(self) -> None:
        """Block until every queued row has reached the file.

        Raises the first background write error, mirroring the synchronous
        failure surface of the previous implementation.
        """
        if self._queue is None:
            return
        if self._aging_unit:
            while self.durable_count < self._sample_index:
                self.check_aging_writer()
                time.sleep(0.01)
        else:
            self._queue.join()
        if self._write_error is not None:
            raise self._write_error

    def close(self) -> None:
        """Drain queued rows, stop the writer thread, then surface failures.

        A stalled aging writer has a bounded shutdown wait. The caller retains
        the last acknowledged sequence and its bounded in-memory tail.
        """
        if self._aging_unit and self._queue is not None:
            self._closing.set()
            self._writer_thread.join(timeout=5)
            if self._writer_thread.is_alive():
                raise TimeoutError("老化记录写入超时，部分数据尚未确认")
        elif self._queue is not None:
            self._queue.join()
            self._queue.put(None)
            if self._writer_thread is not None:
                self._writer_thread.join(timeout=30)
            self._queue = None
            self._writer_thread = None
        elif self._file is not None:
            self._file.flush()
        if self._write_error is not None:
            raise self._write_error
