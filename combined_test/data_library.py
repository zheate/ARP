"""Local SQLite library of completed tests, independent of exported Excel files.

JSONL remains the durable acquisition journal. SQLite stores immutable completed
session snapshots, including spectra and attempts, and can recover from journals.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from .data_browser import matches_current, filter_power_metadata, _empty_summary, _timestamp, _number, inspect_data_record, list_data_records

FIELDS = {
    "current_a": "currentA", "voltage_v": "voltageV", "power_w": "powerW",
    "efficiency": "efficiencyPercent", "peak_wavelength_nm": "peakWavelengthNm",
    "centroid_nm": "centroidNm", "fwhm_nm": "fwhmNm", "pib": "pibPercent", "smsr_db": "smsrDb",
}
LABELS = dict(zip(FIELDS.values(), ("电流", "电压", "功率", "效率 (%)", "峰值波长", "质心波长", "FWHM", "PIB (%)", "SMSR")))


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _archive_detail(detail: dict[str, Any]) -> tuple[str, tuple[str, str] | None]:
    """Keep the original JSON archive and locate curves by UTF-8 byte range.

    Encode each large curve only once, with the same JSON encoder, member
    order and separators as the original whole-object serialization.
    """
    spectra = detail.get("spectra")
    if (not hasattr(sqlite3.Connection, "blobopen") or not isinstance(spectra, list)
            or not all(isinstance(s, dict) and type(s.get("currentA")) in (float, int)
                       and isinstance(s.get("intensity"), (list, tuple)) for s in spectra)
            or sum(len(s["intensity"]) for s in spectra) < 8192):
        return _json(detail), None
    parts = ["{"]
    ranges = []
    for key, value in detail.items():
        if len(parts) > 1:
            parts.append(", ")
        if key != "spectra":
            parts.append(_json({key: value})[1:-1])
            continue
        parts.append('"spectra": [')
        offset = sum(len(part.encode("utf-8")) for part in parts)
        for curve in spectra:
            if ranges:
                parts.append(", ")
                offset += 2
            raw = _json(curve)
            size = len(raw.encode("utf-8"))
            parts.append(raw)
            ranges.append((curve["currentA"], offset, size))
            offset += size
        parts.append("]")
    parts.append("}")
    scalar = {k: v for k, v in detail.items() if k not in {"spectra", "attempts", "session"}}
    return "".join(parts), (_json(scalar), _json(ranges))


def _indexed_detail(db: sqlite3.Connection, record_id: str, current: float | None) -> dict[str, Any] | None:
    if not hasattr(sqlite3.Connection, "blobopen"):
        return None
    row = db.execute("""SELECT r.rowid, i.scalar, i.ranges FROM records r
                        JOIN record_views i ON r.id=i.id WHERE r.id=?""", (record_id,)).fetchone()
    if row is None:
        return None
    detail = json.loads(row[1])
    if current is not None:
        curves = []
        with db.blobopen("records", "detail", row[0], readonly=True) as archive:
            for value, offset, size in json.loads(row[2]):
                if matches_current(value, current):
                    archive.seek(offset)
                    curve = json.loads(archive.read(size))
                    if curve["currentA"] != value:
                        raise ValueError("光谱索引与原始记录不一致")
                    curves.append(curve)
        detail["spectra"] = curves
    filter_power_metadata(detail)
    return detail


def _decode_detail(raw: str) -> dict[str, Any]:
    if len(raw) >= 1_000_000 and raw.startswith("{"):
        try:
            detail = _decode_by_spectrum(raw)
            if detail is not None:
                return detail
        except json.JSONDecodeError:
            # raw_decode skips no whitespace. Recheck with the normal decoder
            # so custom formatting works and malformed JSON still raises.
            pass
    return json.loads(raw)


def _decode_by_spectrum(raw: str) -> dict[str, Any] | None:
    """Give other Python threads a scheduling point between large spectrum rows.

    Only split the outer containers emitted by save(). All values, including
    complete curves, still use the standard JSON decoder and its float semantics.
    Older formatting or unexpected shapes use the original full decoder.
    """
    decode = json.JSONDecoder().raw_decode
    detail: dict[str, Any] = {}
    pos = 1
    while raw.startswith('"', pos):
        key, pos = decode(raw, pos)
        if not raw.startswith(": ", pos):
            break
        pos += 2
        if key == "spectra" and raw.startswith("[", pos):
            rows = []
            pos += 1
            if not raw.startswith("]", pos):
                while True:
                    row, pos = decode(raw, pos)
                    rows.append(row)
                    if not raw.startswith(", ", pos):
                        break
                    pos += 2
            if not raw.startswith("]", pos):
                break
            detail[key] = rows
            pos += 1
        else:
            detail[key], pos = decode(raw, pos)
        if pos == len(raw) - 1 and raw[pos] == "}":
            return detail
        if not raw.startswith(", ", pos):
            break
        pos += 2
    return None


class DataLibrary:
    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript('''
            CREATE TABLE IF NOT EXISTS records (
                id TEXT PRIMARY KEY, sn TEXT NOT NULL, station TEXT NOT NULL,
                time_ms REAL NOT NULL, summary TEXT NOT NULL, detail TEXT NOT NULL,
                source BLOB
            );
            CREATE INDEX IF NOT EXISTS records_time ON records(time_ms DESC);
            CREATE INDEX IF NOT EXISTS records_sn ON records(sn);
            CREATE TABLE IF NOT EXISTS journals (path TEXT PRIMARY KEY, version TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS record_views (
                id TEXT PRIMARY KEY, scalar TEXT NOT NULL, ranges TEXT NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS invalidate_view_update AFTER UPDATE OF id,detail ON records
                BEGIN DELETE FROM record_views WHERE id=OLD.id; END;
            CREATE TRIGGER IF NOT EXISTS invalidate_view_delete AFTER DELETE ON records
                BEGIN DELETE FROM record_views WHERE id=OLD.id; END;
            CREATE TRIGGER IF NOT EXISTS invalidate_view_replace AFTER INSERT ON records
                BEGIN DELETE FROM record_views WHERE id=NEW.id; END;
        ''')
        try:
            with db:
                yield db
        finally:
            db.close()

    def save(self, detail: dict[str, Any], *, source: bytes | None = None) -> bool:
        record = detail["record"]
        if record["flowStatus"] != "completed" or record["validPointCount"] == 0:
            return False
        archive, view = _archive_detail(detail)
        with self._connect() as db:
            result = db.execute(
                "INSERT OR IGNORE INTO records VALUES (?, ?, ?, ?, ?, ?, ?)",
                (record["id"], record["sn"], record["station"], record["timeMs"],
                 _json(record), archive, source),
            )
            if result.rowcount and view is not None and db.execute("PRAGMA encoding").fetchone()[0] == "UTF-8":
                db.execute("INSERT INTO record_views VALUES (?, ?, ?)", (record["id"], *view))
            return result.rowcount == 1

    def ingest_journal(self, path: Path) -> bool:
        version = str(path.stat().st_mtime_ns) + ':' + str(path.stat().st_size)
        with self._connect() as db:
            if db.execute("SELECT 1 FROM journals WHERE path=? AND version=?", (str(path), version)).fetchone():
                return False
        session = None
        records: dict[float, dict[str, Any]] = {}
        attempts = []
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                event = json.loads(line)
                if event.get("type") in {"session_start", "session_completed"}:
                    session = event["session"]
                elif event.get("type") == "point_committed":
                    record = event["record"]
                    records[record["current_a"]] = record
                    attempts.append(event["attempt"])
                elif event.get("type") == "attempt_rejected":
                    attempts.append(event["attempt"])
        added = False
        if session and session["status"] == "completed" and records:
            workbook = Path(session["workbook_path"])
            started = _timestamp(session["started_at_utc"]) or path.stat().st_mtime * 1000
            summary = _empty_summary(workbook, session["ended_at_utc"] or session["started_at_utc"], started)
            settings = session.get("settings", {})
            summary.update(id='session:' + session["session_id"], sessionId=session["session_id"],
                           sn=session["sn"], snSource="metadata", station=session["station"],
                           stationId=str(settings.get("stationId", "")),
                           temperature=str(settings.get("testTemperatureC", "")),
                           testMode=session["mode"], flowStatus="completed", timeSource="session", storage="database")
            points = []
            spectra = []
            for index, record in enumerate(sorted(records.values(), key=lambda r: r["current_a"]), 1):
                point = {field: _number(record.get(key)) for key, field in FIELDS.items()}
                for field in ("efficiencyPercent", "pibPercent"):
                    if point[field] is not None:
                        point[field] *= 100
                point["rowId"] = index
                points.append(point)
                wavelength = record.get("wavelength", [])
                intensity = record.get("intensity", [])
                pairs = [(w, i) for w, i in zip(wavelength, intensity) if _number(w) is not None and _number(i) is not None]
                if pairs:
                    peak = max(pairs, key=lambda pair: pair[1])
                    spectra.append({"currentA": record["current_a"], "wavelengthNm": [p[0] for p in pairs],
                                    "intensity": [p[1] for p in pairs], "peakWavelengthNm": peak[0], "maxIntensity": peak[1]})
            currents = [p["currentA"] for p in points if p["currentA"] is not None and p["powerW"] is not None]
            summary.update(pointCount=len(points), validPointCount=len(currents),
                           minimumCurrentA=min(currents) if currents else None, maximumCurrentA=max(currents) if currents else None)
            detail = {"record": summary, "points": points, "columnLabels": LABELS,
                      "metadata": {"会话编号": session["session_id"], "开始时间 UTC": session["started_at_utc"],
                                   "结束时间 UTC": session["ended_at_utc"] or "", "归档来源": "本地测试会话",
                                   "测试配置": json.dumps(settings, ensure_ascii=False),
                                   "设备信息": json.dumps(session.get("devices", []), ensure_ascii=False)},
                      "warnings": [], "spectra": spectra, "attempts": attempts, "session": session}
            added = self.save(detail, source=path.read_bytes())
        # Cache only a stable read. Concurrent completion will be picked up next time.
        after = str(path.stat().st_mtime_ns) + ':' + str(path.stat().st_size)
        if version == after:
            with self._connect() as db:
                db.execute("INSERT OR REPLACE INTO journals VALUES (?, ?)", (str(path), version))
        return added

    def recover(self, journal_root: Path) -> list[str]:
        warnings = []
        if journal_root.exists():
            # A refresh usually sees only unchanged journals. Read the index
            # once instead of opening and initializing SQLite for every file.
            # Changed files still pass through ingest_journal's stable-read check.
            with self._connect() as db:
                indexed_versions = dict(db.execute("SELECT path, version FROM journals"))
            for path in sorted(journal_root.glob("*/*.jsonl")):
                try:
                    stat = path.stat()
                    version = f"{stat.st_mtime_ns}:{stat.st_size}"
                    if indexed_versions.get(str(path)) == version:
                        continue
                    self.ingest_journal(path)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    warnings.append(f"会话 {path.stem} 尚未同步：{exc}")
        return warnings

    def import_excel(self, params: dict[str, Any]) -> dict[str, Any]:
        listing = list_data_records({"rootPath": params.get("rootPath", ""), "refresh": True, "pageSize": 200})
        imported = skipped = 0
        warnings = list(listing["warnings"])
        for page in range(1, listing["pageCount"] + 1):
            batch = listing if page == 1 else list_data_records({"rootPath": params["rootPath"], "page": page, "pageSize": 200})
            for record in batch["records"]:
                if record["flowStatus"] != "completed" or record["readStatus"] != "readable" or not record["validPointCount"]:
                    skipped += 1
                    continue
                try:
                    path = Path(record["sourcePath"])
                    before = path.stat()
                    detail = inspect_data_record({"path": str(path), "includeSpectra": True})
                    source = path.read_bytes()
                    after = path.stat()
                    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                        raise ValueError("文件正在更新，请稍后重试")
                    summary = detail["record"]
                    summary.update(id='session:' + summary["sessionId"] if summary["sessionId"] else 'excel:' + hashlib.sha256(source).hexdigest(), storage="database")
                    detail["metadata"]["归档来源"] = "Excel 导入（已备份完整工作簿）"
                    if self.save(detail, source=source):
                        imported += 1
                    else:
                        skipped += 1
                except (OSError, ValueError) as exc:
                    warnings.append(f'{record["fileName"]}：{exc}')
        return {"imported": imported, "skipped": skipped, "warnings": warnings}

    def inspect(self, record_id: str, *, include_spectra: bool = False,
                current: float | None = None) -> dict[str, Any]:
        selected = include_spectra and current is not None
        curves = None
        with self._connect() as db:
            # Hold one read snapshot across the index and the source bytes.
            db.execute("BEGIN")
            if not include_spectra or selected:
                indexed = _indexed_detail(db, record_id, current if selected else None)
                if indexed is not None:
                    return indexed
            # Scalar charts do not use the full-resolution spectra or raw
            # attempts. Drop those fields before crossing into Python to avoid
            # allocating millions of floats only to discard them immediately.
            projection = "json_remove(detail, '$.spectra', '$.attempts', '$.session')"
            if include_spectra and not selected:
                projection = "detail"
            try:
                row = db.execute(f"SELECT {projection} FROM records WHERE id=?", (record_id,)).fetchone()
                if selected and row is not None:
                    # Narrow candidates in SQLite. Apply exact six-place grouping
                    # in Python after decoding the original, unrounded values.
                    curves = [json.loads(item[0]) for item in db.execute(
                        """SELECT j.value FROM records r, json_each(r.detail, '$.spectra') j
                           WHERE r.id=? AND j.type='object'
                           AND abs(json_extract(j.value, '$.currentA') - ?) <= 0.000002
                           ORDER BY j.key""", (record_id, current))]
            except sqlite3.OperationalError as exc:
                # Retain compatibility with Python distributions built without
                # SQLite's optional JSON functions. Other database errors matter.
                if not any(msg in str(exc) for msg in ("no such function: json_remove", "no such table: json_each", "no such function: json_extract")):
                    raise
                row = db.execute("SELECT detail FROM records WHERE id=?", (record_id,)).fetchone()
        if row is None:
            raise ValueError("数据库中未找到此测试记录，请刷新")
        detail = _decode_detail(row[0]) if include_spectra else json.loads(row[0])
        if selected:
            candidates = curves if curves is not None else detail.get("spectra") or []
            detail["spectra"] = [s for s in candidates if matches_current(s["currentA"], current)]
        filter_power_metadata(detail)
        # Spectra and raw attempts are retained in the database, not sent with scalar charts.
        return {key: value for key, value in detail.items() if key not in ({"attempts", "session"} if include_spectra else {"spectra", "attempts", "session"})}

    def list(self, params: dict[str, Any]) -> dict[str, Any]:
        page, page_size = params.get("page", 1), params.get("pageSize", 50)
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 200:
            raise ValueError("无效页码或每页记录数")
        clauses, values = [], []
        if params.get("sn"):
            # Literal substring matching, so underscores and percent signs in SN are not wildcards.
            clauses.append("instr(lower(sn), lower(?)) > 0")
            values.append(str(params["sn"]).strip())
        if params.get("station"):
            clauses.append("station=?")
            values.append(params["station"])
        for name, operator in (("fromMs", ">="), ("toMs", "<")):
            if params.get(name) is not None:
                value = _number(params[name])
                if value is None:
                    raise ValueError("日期筛选必须为有效时间")
                clauses.append(f"time_ms {operator} ?")
                values.append(value)
        if params.get("fromMs") is not None and params.get("toMs") is not None and float(params["fromMs"]) >= float(params["toMs"]):
            raise ValueError("开始日期不能晚于结束日期")
        if params.get("status") not in (None, "", "completed"):
            clauses.append("0")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connect() as db:
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) FROM records" + where, values).fetchone()[0]
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            rows = db.execute("SELECT summary FROM records" + where + " ORDER BY time_ms DESC, id LIMIT ? OFFSET ?", [*values, page_size, (page-1)*page_size]).fetchall()
            count = db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            stations = [row[0] for row in db.execute("SELECT DISTINCT station FROM records WHERE station != '' ORDER BY station")]
        return {"records": [json.loads(row[0]) for row in rows], "total": total, "fileCount": count,
                "page": page, "pageCount": pages, "rootPath": str(self.path), "indexedAtMs": time.time()*1000,
                "warnings": [], "errorCount": 0, "stations": stations, "statuses": ["completed"]}
