"""Run with python -m tests.aging_endurance. No device drivers or host backend.

Four concurrent synthetic histories, 5000 hours at 1 minute/row. Accelerates time
and uses the synchronous file writer with one final fsync, not 1.2M disk barriers.
The regular worker tests exercise per-row disk barriers and real time.
"""
import json
import os
import tempfile
import tracemalloc
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from openpyxl import load_workbook
from combined_test.aging_archive import AgingArchive, AgingTrend
from combined_test.automation import AgingSchedule
from combined_test.automatic_samples import AutomaticSampleRecorder
from combined_test.excel_export import save_aging_records


def simulate(lane):
    def power(i):
        return lane + (i % 8192) / 1024

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        plan = AgingSchedule(5000 * 3600000, 60000)
        config = dict(agingSchedule=dict(durationMs=plan.duration_ms, intervalMs=60000,
                                         durationUnit="h", intervalUnit="min"),
                      powerSupplyKind="mock", powerMeterResource="mock", powerMeterSerialNumber="mock",
                      softwareGain=1, targetCurrentA=1)
        book = root / "result.xlsx"
        source = root / "result.aging.csv"
        archive = AgingArchive(root / "simulate.json", dict(settings=config, csv=str(source)))
        session = SimpleNamespace(settings=config, workbook_path=book, sn=f"SIM-{lane}", station=str(lane),
                                  started_at_utc="simulation", shutdown_confirmed=None,
                                  termination_reason="simulation", ended_at_utc=None)
        trend = AgingTrend()
        checkpoints = {}
        tracemalloc.start()
        with source.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = AutomaticSampleRecorder(source, file=stream, aging_unit="min")
            for i, seconds in enumerate(plan, 1):
                point = {"elapsedMinutes": seconds / 60, "powerW": power(i), "receivedS": seconds}
                trend.append(point)
                writer.write_aging(point["elapsedMinutes"], point["powerW"])
                if i in (4320, 60000, 150000, 300000):
                    checkpoints[i] = tracemalloc.get_traced_memory()[0]
            stream.flush()
            os.fsync(stream.fileno())
        tracemalloc.stop()
        assert len(trend) <= 600 and trend.total == 300000
        assert trend[0]["elapsedMinutes"] == 1 and trend[-1]["elapsedMinutes"] == 300000
        assert max(checkpoints.values()) - min(checkpoints.values()) < 512 * 1024
        archive.finish(session, trend, trend.total)
        save_aging_records(session, archive.points(plan))
        assert archive.count == len(plan)
        wb = load_workbook(book, read_only=True)
        try:
            count = 0
            for count, row in enumerate(wb["老化记录"].iter_rows(min_row=2, values_only=True), 1):
                assert row == (count, power(count)), (count, row)
            assert count == len(plan)
        finally:
            wb.close()
        return dict(lane=lane, checked=count, display=len(trend), tracked_bytes=checkpoints)


if __name__ == "__main__":
    with ProcessPoolExecutor(4) as pool:
        print(json.dumps(list(pool.map(simulate, range(1, 5))), indent=2))
