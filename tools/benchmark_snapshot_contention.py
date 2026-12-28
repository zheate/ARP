"""Run python -m tools.benchmark_snapshot_contention from the ARP root.

Compare full-record decoding with per-spectrum decoding under the same
50 ms synthetic snapshot loop. No device discovery, pipe, Rust or WebView.
"""
from __future__ import annotations

import json
import platform
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import numpy as np

from combined_test.data_library import DataLibrary
from tauri_bridge.json_codec import encode_response
from tools.benchmark_realtime_transport import fixture


def measure(library, backend, params):
    def read_records():
        elapsed = []
        for _ in range(4):
            time.sleep(0.14)
            start = time.perf_counter()
            detail = library.inspect("test", include_spectra=True)
            elapsed.append((time.perf_counter() - start) * 1000)
            encode_response({"v": 2, "id": "1", "ok": True, "result": detail})
            del detail
        time.sleep(0.15)
        return elapsed

    starts = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(read_records)
        while not task.done():
            start = time.perf_counter()
            starts.append(start)
            encode_response({"v": 2, "id": "2", "ok": True, "result": backend.snapshot(params)})
            time.sleep(max(0, start + 0.05 - time.perf_counter()))
        reads = task.result()
    intervals = np.diff(starts) * 1000
    return {
        "read_median_ms": float(np.median(reads)),
        "snapshot_intervals": len(intervals),
        "interval_p95_ms": float(np.percentile(intervals, 95)),
        "interval_max_ms": float(intervals.max()),
    }


def run():
    with tempfile.TemporaryDirectory(prefix="arp-contention-") as directory:
        backend = fixture(directory, 8192)
        try:
            frame = backend.runtime.latest_spectrum
            rng = np.random.default_rng(85)
            frame.intensity[:] = rng.uniform(100, 50000, 8192).tolist()
            library = DataLibrary(Path(directory) / "library.sqlite3")
            detail = {
                "record": {"id": "test", "sn": "test", "station": "1", "timeMs": 1,
                           "flowStatus": "completed", "validPointCount": 100},
                "points": [{"currentA": i, "powerW": i * 2} for i in range(100)],
                "spectra": [{"currentA": i, "wavelengthNm": frame.wavelength,
                             "intensity": rng.uniform(100, 50000, 8192).tolist()} for i in range(100)],
                "metadata": {}, "warnings": [],
            }
            library.save(detail)
            revisions = backend.snapshot({"view": "automatic"})["seriesRevisions"]
            params = {"view": "automatic", "since": {**revisions, "spectrum": 0, "power": 0},
                      "cursors": {"power": 119.8}}
            for baseline in (True, False) * 3:
                override = patch("combined_test.data_library._decode_detail", json.loads)
                with override if baseline else nullcontext():
                    if library.inspect("test", include_spectra=True) != detail:
                        raise AssertionError("Full spectrum data changed")
                    result = measure(library, backend, params)
                    print(json.dumps({"baseline": baseline, **result}), flush=True)
        finally:
            backend.export_worker.graceful_stop()


if __name__ == "__main__":
    print(platform.platform(), platform.python_version())
    run()
