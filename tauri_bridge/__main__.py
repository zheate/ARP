"""JSON lines with an optional negotiated binary tail for live spectra."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

from combined_test.runtime_logging import configure_runtime_logging, get_runtime_logger

_ENTRY_IMPORT_STARTED = time.perf_counter()

from .service import BACKGROUND_FILE_TASK_METHODS, SAFETY_TASK_METHODS, BridgeService
from .json_codec import encode_response
from .spectrum_transport import spectrum_frame


_ENTRY_IMPORT_MS = (time.perf_counter() - _ENTRY_IMPORT_STARTED) * 1000.0

_protocol_stdout: object | None = None
_protocol_stdout_lock = threading.Lock()
_LOGGER = get_runtime_logger("tauri_bridge")


def _reserve_protocol_stdout() -> None:
    """Keep protocol output isolated from device-library diagnostics."""

    global _protocol_stdout
    if _protocol_stdout is None:
        _protocol_stdout = sys.stdout
    sys.stdout = sys.stderr


def _read_request_lines() -> Iterator[str]:
    """Decode the Rust bridge pipe as UTF-8, independent of Windows locale."""
    input_buffer = getattr(sys.stdin, "buffer", None)
    if input_buffer is not None:
        for raw_line in input_buffer:
            yield raw_line.decode("utf-8")
        return
    for line in sys.stdin:
        yield line


def _write_response(response: dict[str, object]) -> None:
    header, samples = spectrum_frame(response)
    payload = encode_response(header)
    with _protocol_stdout_lock:
        protocol_stdout = _protocol_stdout or sys.stdout
        output = getattr(protocol_stdout, "buffer", None)
        if output is not None:
            # The desktop launches Python with -u. A raw pipe may accept
            # only part of a write. Finish both parts under the same lock.
            for part in (payload, samples):
                remaining = memoryview(part)
                while remaining:
                    written = output.write(remaining)
                    if not written:
                        raise BrokenPipeError("后端响应写入中断")
                    remaining = remaining[written:]
            output.flush()
            return
        if samples:
            payload = encode_response({k: v for k, v in response.items() if k != "_spectrumTransport"})
        protocol_stdout.write(payload.decode("utf-8"))
        protocol_stdout.flush()


def _request_method(line: str) -> str:
    try:
        request = json.loads(line)
    except json.JSONDecodeError:
        return ""
    return str(request.get("method", "")) if isinstance(request, dict) else ""


def _run_read_only() -> int:
    _LOGGER.warning("Python 后端以只读模式启动；硬件控制不可用")
    service = BridgeService()
    try:
        for line in _read_request_lines():
            if line.strip():
                _write_response(service.handle_line(line))
    except KeyboardInterrupt:
        return 0
    return 0


def _run_headless_backend() -> int:
    """Serve requests without a GUI event loop or Qt dependency."""

    started_at = time.perf_counter()
    from .headless_backend import HeadlessBackend
    loaded_at = time.perf_counter()
    backend = HeadlessBackend()
    initialized_at = time.perf_counter()
    service = BridgeService(backend)
    backend.start_remembered_device_discovery()
    writer_queue: queue.Queue[dict[str, object] | None] = queue.Queue()

    def write_responses() -> None:
        while True:
            response = writer_queue.get()
            if response is None:
                return
            _write_response(response)

    writer_thread = threading.Thread(
        target=write_responses,
        name="tauri-stdout",
        daemon=True,
    )
    writer_thread.start()
    from .aging import COUNT
    aging_stops = ThreadPoolExecutor(max_workers=COUNT, thread_name_prefix="aging-stop")
    aging_executor = ThreadPoolExecutor(max_workers=COUNT, thread_name_prefix="aging-command")
    regular_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bridge-command")
    snapshot_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bridge-snapshot")
    safety_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="safety-command")
    file_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="report-task")

    def submit_request(
        executor: ThreadPoolExecutor,
        request_line: str,
        queued_at: float,
        *,
        file_task: bool = False,
    ) -> None:
        command_generation = backend.capture_command_generation()
        executor.submit(
            lambda: writer_queue.put(
                service.handle_line(
                    request_line,
                    queued_at_monotonic=queued_at,
                    file_task=file_task,
                    command_generation=command_generation,
                )
            )
        )

    _LOGGER.info("后端启动阶段 | entry_import_ms=%.3f | backend_import_ms=%.3f | initialize_ms=%.3f | ready_ms=%.3f", _ENTRY_IMPORT_MS, (loaded_at - started_at) * 1000.0, (initialized_at - loaded_at) * 1000.0, (time.perf_counter() - started_at) * 1000.0)
    _LOGGER.info("Tauri headless Python hardware backend is ready")
    try:
        for line in _read_request_lines():
            if not line.strip():
                continue
            queued_at = time.perf_counter()
            method = _request_method(line)
            if method in SAFETY_TASK_METHODS:
                submit_request(aging_stops if method == "aging.stop" else safety_executor, line, queued_at)
            elif method in {"aging.command", "aging.open"}:
                submit_request(aging_executor, line, queued_at)
            elif method in {"app.snapshot", "aging.overview"}:
                submit_request(snapshot_executor, line, queued_at)
            elif method in BACKGROUND_FILE_TASK_METHODS:
                submit_request(file_executor, line, queued_at, file_task=True)
            else:
                submit_request(regular_executor, line, queued_at)
    except KeyboardInterrupt:
        pass
    finally:
        aging_stops.shutdown(wait=True, cancel_futures=False)
        aging_executor.shutdown(wait=True, cancel_futures=True)
        safety_executor.shutdown(wait=True, cancel_futures=False)
        snapshot_executor.shutdown(wait=True, cancel_futures=False)
        regular_executor.shutdown(wait=True, cancel_futures=False)
        file_executor.shutdown(wait=False, cancel_futures=True)
        if backend.aging:
            backend.aging.close()
        backend.export_worker.graceful_stop()
        writer_queue.put(None)
        writer_thread.join(timeout=2.0)
    return 0


def main() -> int:
    configure_runtime_logging(process_role="tauri-python-backend")
    _reserve_protocol_stdout()
    try:
        return _run_headless_backend()
    except (ImportError, ModuleNotFoundError) as exc:
        _LOGGER.exception("活动后端依赖加载失败，切换到只读模式")
        sys.stderr.write(f"Active backend unavailable; using read-only mode: {exc}\n")
        sys.stderr.flush()
        return _run_read_only()


if __name__ == "__main__":
    raise SystemExit(main())
