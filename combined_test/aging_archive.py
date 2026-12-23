"""Timed aging: bounded display history and recoverable, ordered CSV records."""
from __future__ import annotations

import csv
import json
import math
import os
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from .automatic_samples import AGING_QUEUE_SIZE, aging_result_header, aging_result_row
from .session_journal import _json_value


class AgingTrend(list):
    """Merge adjacent time buckets, keeping both extrema in chronological order."""

    def __init__(self):
        super().__init__()
        self.clear()

    def clear(self):
        super().clear()
        self.total = 0
        # One in progress, one rejected on overflow, plus the bounded writer queue.
        self.recent = deque(maxlen=AGING_QUEUE_SIZE + 2)
        self.width = 1
        self._buckets = []

    @staticmethod
    def _extremes(points):
        low = min(points, key=lambda p: p["powerW"])
        high = max(points, key=lambda p: p["powerW"])
        if low is high:
            return [low]
        return sorted((low, high), key=lambda p: p["elapsedMinutes"])

    def append(self, point):
        self.recent.append(point)
        self.total += 1
        if self.total <= 600:
            super().append(point)
            return
        # The first and most recent samples are never part of a merged bucket.
        if self.total == 601:
            self._buckets = [[p] for p in self[1:-1]]
        previous = self[-1]
        if (self.total - 3) % self.width:
            self._buckets[-1] = self._extremes([*self._buckets[-1], previous])
        else:
            self._buckets.append([previous])
        while len(self._buckets) > 299:
            buckets = self._buckets
            self._buckets = [self._extremes(buckets[i] + (buckets[i+1] if i+1 < len(buckets) else []))
                             for i in range(0, len(buckets), 2)]
            self.width *= 2
        self[1:] = [p for bucket in self._buckets for p in bucket] + [point]


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(_json_value(data), stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class AgingArchive:
    """Index lives with local settings, even if the selected destination disappears."""

    def __init__(self, marker, metadata):
        self.marker = marker
        self.metadata = metadata
        self.path = Path(metadata["csv"])
        self.unit = (metadata["settings"].get("agingSchedule") or {}).get("intervalUnit", "min")

    @classmethod
    def begin(cls, root, session, path):
        marker = root / "aging-pending" / (session.session_id + ".json")
        data = _json_value(session)
        data["csv"] = str(path.resolve())
        data["workbook_path"] = str(session.workbook_path.resolve())
        atomic_json(marker, data)
        return cls(marker, data)

    def finish(self, session, trend, durable):
        sampled = trend.total
        missing = sampled - durable
        if not 0 <= missing <= len(trend.recent):
            raise ValueError("老化记录写入序号不一致")
        self.metadata["tail"] = list(trend.recent)[-missing:] if missing else []
        self.metadata["durable"] = durable
        self.metadata.update(termination_reason=session.termination_reason,
                             shutdown_confirmed=session.shutdown_confirmed,
                             ended_at_utc=session.ended_at_utc, sampled=sampled,
                             workbook_path=str(session.workbook_path.resolve()))
        atomic_json(self.marker, self.metadata)

    def complete(self):
        self.marker.unlink(missing_ok=True)

    def points(self, schedule, *, recover=False):
        """Validate the implied sequence against the frozen schedule, including the short last interval."""
        self.warning = ""
        self.count = 0
        self.last = None
        durable = self.metadata.get("durable")
        if durable != 0:
            yield from self._read_csv(schedule, recover, durable)
        if durable is not None and self.count != durable:
            if recover:
                self.warning = self.warning or "CSV 条数与写盘记录不符，保留原文件"
                return
            raise ValueError("老化记录文件条数不符，原文件保留")
        for point in self.metadata.get("tail", ()):
            if (self.count >= len(schedule) or point["elapsedMinutes"] != schedule[self.count] / 60
                    or not math.isfinite(point["powerW"])):
                raise ValueError("老化补充记录无效")
            self.last = aging_result_row(point["elapsedMinutes"], point["powerW"], self.unit)[0]
            self.count += 1
            yield point

    def _read_csv(self, schedule, recover, durable):
        with self.path.open("rb") as stream:
            header = stream.readline(512).decode("utf-8-sig")
            if tuple(next(csv.reader([header]))) != aging_result_header(self.unit):
                raise ValueError("老化记录表头或单位不匹配")
            while (durable is None or self.count < durable) and (raw := stream.readline(512)):
                try:
                    if not raw.endswith(b"\n") or self.count >= len(schedule):
                        raise ValueError
                    elapsed, power = map(float, raw.decode("ascii").strip().split(","))
                    minutes = schedule[self.count] / 60
                    if elapsed != aging_result_row(minutes, power, self.unit)[0] or not math.isfinite(power):
                        raise ValueError
                except (ValueError, UnicodeError):
                    self.warning = f"第 {self.count + 1} 条记录不完整或次序错误，原文件保留"
                    if not recover:
                        raise ValueError(self.warning) from None
                    break
                self.count += 1
                self.last = elapsed
                yield {"elapsedMinutes": minutes, "powerW": power}

    def inspect(self, schedule):
        for _ in self.points(schedule, recover=True):
            pass
        return dict(id=self.metadata["session_id"], sn=self.metadata["sn"], count=self.count,
                    planned=len(schedule), last=self.last, unit=self.unit, warning=self.warning,
                    path=str(self.path), started=self.metadata["started_at_utc"],
                    confirmed=self.metadata.get("shutdown_confirmed") is True)

    def recover(self, schedule, save):
        info = self.inspect(schedule)
        data = dict(self.metadata)
        target = Path(data["workbook_path"])
        # A published workbook (including one from an earlier recovery) is immutable.
        suffix = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        data["workbook_path"] = target.with_name(f"{target.stem}.recovered-{suffix}.xlsx")
        reason = data.get("termination_reason") or "软件异常退出，测试中断，实际中断时间未知"
        data["termination_reason"] = f"{reason}，恢复 {info['count']}/{len(schedule)} 条。{info['warning']}"
        def verified():
            yield from self.points(schedule, recover=True)
            if self.count != info["count"] or self.warning != info["warning"]:
                raise ValueError("老化记录已变化，请重新检查")

        save(SimpleNamespace(**data), verified())
        self.complete()
        return str(data["workbook_path"])
