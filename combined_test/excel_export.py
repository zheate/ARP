"""Excel workbook export for combined test sessions."""

from __future__ import annotations

import csv
import math
import os
import re
import time
from array import array
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FunctionType
from zipfile import ZipFile
from typing import Any, Iterable

import numpy as np
import xlsxwriter

from openpyxl import Workbook as OpenpyxlWorkbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font
from openpyxl.worksheet.worksheet import Worksheet as OpenpyxlWorksheet
from xlsxwriter import Workbook as XlsxWriterWorkbook
from xlsxwriter.format import Format as XlsxWriterFormat
from xlsxwriter.utility import xl_col_to_name
from xlsxwriter.worksheet import Worksheet as XlsxWriterWorksheet

from .automatic_samples import AGING_UNIT_MINUTES, aging_result_header, aging_result_row


RESULT_HEADERS = (
    "电流(A)",
    "电压(V)",
    "功率(W)",
    "电光效率",
    "中心波长(nm)",
    "质心波长(nm)",
    "FWHM(nm)",
    "PIB",
    "SMSR(dB)",
)
EXPORT_WORKBOOK_SCHEMA_VERSION = "1"
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_REPLACE_RETRY_DELAYS_S = (0.05, 0.10, 0.20, 0.40, 0.80)
SECOND_SAMPLE_HEADERS = (
    "时间(s)",
    "功率(W)",
    "效率",
    "电压(V)",
    "中心波长(nm)",
    "质心波长(nm)",
    "FWHM(nm)",
    "PIB",
)
_DATA_HEADER_COLOR = "#D9EAF7"
_SPECTRUM_SAMPLES_PER_SHEET = 16_384 // 2


@dataclass(frozen=True)
class ExcelTestRecord:
    current_a: float
    voltage_v: float
    power_w: float
    efficiency: float
    peak_wavelength_nm: float
    centroid_nm: float
    fwhm_nm: float
    pib: float
    wavelength: Iterable[float]
    intensity: Iterable[float]
    smsr_db: float = math.nan
    test_station: str = ""
    current_source: str = ""


def sanitize_sn(sn: str) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", sn.strip()).rstrip(". ")
    if not cleaned:
        raise ValueError("SN 不能为空")
    return cleaned


def sanitize_test_station(test_station: str) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", test_station.strip()).rstrip(". ")
    if not cleaned:
        raise ValueError("测试站别不能为空")
    return cleaned


def build_test_workbook_path(
    output_dir: Path,
    sn: str,
    test_time: datetime,
    test_station: str = "",
) -> Path:
    """Build ``root/SN/station/YYYY_MM_DD_HH_MM.xlsx`` for a test session."""
    session_dir = Path(output_dir).expanduser() / sanitize_sn(sn)
    if test_station.strip():
        session_dir /= sanitize_test_station(test_station)
    filename = f"{test_time.strftime('%Y_%m_%d_%H_%M')}.xlsx"
    return session_dir / filename


def reserve_test_workbook_path(base: Path, session_id: str) -> Path:
    """Reserve a session destination before its asynchronous export exists.

    Tiny reservation files survive restarts and failed exports. They are not
    workbooks, and prevent a new session from taking a pending session's name.
    The same session can safely retry or retarget back to its previous path.
    """
    base = Path(base).expanduser()
    base.parent.mkdir(parents=True, exist_ok=True)
    reservations = base.parent / ".arp-reservations"
    reservations.mkdir(exist_ok=True)
    index = 1
    while True:
        candidate = base if index == 1 else base.with_stem(f"{base.stem}_{index:02d}")
        reservation = reservations / f"{candidate.name}.session"
        try:
            owner = reservation.read_text(encoding="utf-8")
        except FileNotFoundError:
            owner = None
        if owner == session_id:
            return candidate
        if owner is None and not candidate.exists():
            try:
                with reservation.open("x", encoding="utf-8") as stream:
                    stream.write(session_id)
                    stream.flush()
                    os.fsync(stream.fileno())
            except FileExistsError:
                pass
            else:
                if not candidate.exists():
                    return candidate
        index += 1


def _finite_or_none(value: float) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None


def _session_test_temperature(session: Any | None) -> str:
    if session is None:
        return ""
    settings = getattr(session, "settings", {}) or {}
    if not isinstance(settings, dict):
        return ""
    return str(settings.get("testTemperatureC", "") or "").strip()


def _replace_file_with_retry(source: Path, target: Path) -> None:
    """Atomically replace a workbook despite short-lived Windows file locks."""
    for attempt in range(len(WINDOWS_REPLACE_RETRY_DELAYS_S) + 1):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt >= len(WINDOWS_REPLACE_RETRY_DELAYS_S):
                raise
            time.sleep(WINDOWS_REPLACE_RETRY_DELAYS_S[attempt])


def _aging_conditions(session):
    schedule = session.settings.get("agingSchedule")
    if schedule:
        interval_unit = schedule["intervalUnit"]
        duration_unit = schedule["durationUnit"]
        timing = (
            (f"老化总时长 ({duration_unit})", schedule["durationMs"] / 60_000 / AGING_UNIT_MINUTES[duration_unit]),
            (f"记录间隔 ({interval_unit})", schedule["intervalMs"] / 60_000 / AGING_UNIT_MINUTES[interval_unit]),
        )
    else:
        timing = (("计划记录点 (min)", session.settings["agingRecordMinutes"]),)
    return (
        ("样品 SN", session.sn), ("站别", session.station), ("开始时间 (UTC)", session.started_at_utc),
        ("测试温度", _session_test_temperature(session)), ("电源", session.settings["powerSupplyKind"]),
        ("功率计", session.settings["powerMeterResource"]), ("探头 SN", session.settings["powerMeterSerialNumber"]),
        ("功率系数", session.settings["softwareGain"]), ("目标电流 (A)", session.settings["targetCurrentA"]), *timing,
        ("结束原因", session.termination_reason), ("下电确认", "已确认" if session.shutdown_confirmed else "未确认"),
    )


def save_aging_records(session: Any, points: Iterable[dict[str, float]]) -> None:
    """Stream rows directly from the verified CSV without copying the history."""
    target = session.workbook_path
    temporary = target.with_name(f".{target.stem}.tmp.xlsx")
    unit = (session.settings.get("agingSchedule") or {}).get("intervalUnit", "min")
    try:
        with XlsxWriterWorkbook(str(temporary), {"constant_memory": True, "strings_to_formulas": False,
                                                "strings_to_urls": False}) as workbook:
            sheet = workbook.add_worksheet("老化记录")
            sheet.freeze_panes(1, 0)
            sheet.set_column(0, 0, 20)
            sheet.set_column(1, 1, 24)
            sheet.write_row(0, 0, aging_result_header(unit))
            for i, point in enumerate(points, 1):
                row = aging_result_row(point["elapsedMinutes"], point["powerW"], unit)
                if sheet.write_row(i, 0, row):
                    raise ValueError("老化记录超出 Excel 单表行数")
            info = workbook.add_worksheet("测试条件")
            info.set_column(0, 0, 24)
            info.set_column(1, 1, 64)
            for i, pair in enumerate(_aging_conditions(session)):
                info.write_row(i, 0, pair)
        _replace_file_with_retry(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _save_openpyxl_workbook_atomically(workbook: OpenpyxlWorkbook, target: Path) -> None:
    temporary = target.with_name(f".{target.stem}.tmp.xlsx")
    try:
        workbook.save(temporary)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        # Release every openpyxl/ZipFile handle before Windows replaces the
        # existing workbook. This also makes antivirus/indexer locks shorter.
        workbook.close()

    try:
        _replace_file_with_retry(temporary, target)
    except PermissionError as exc:
        raise RuntimeError(
            f"Excel 文件暂时被占用，无法更新 {target.name}；"
            f"完整临时文件已保留：{temporary}"
        ) from exc


def _ensure_result_headers(sheet: OpenpyxlWorksheet) -> None:
    for column, header in enumerate(RESULT_HEADERS, start=1):
        cell = sheet.cell(row=2, column=column, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center")
    sheet.column_dimensions["I"].width = 12


def _create_openpyxl_workbook() -> OpenpyxlWorkbook:
    workbook = OpenpyxlWorkbook()
    sheet = workbook.active
    sheet.title = "测试数据"
    sheet["A1"] = "LIV"
    sheet["J1"] = "光谱"
    _ensure_result_headers(sheet)

    sheet.freeze_panes = "A3"
    sheet.column_dimensions["A"].width = 12
    sheet.column_dimensions["B"].width = 12
    sheet.column_dimensions["C"].width = 12
    sheet.column_dimensions["D"].width = 12
    sheet.column_dimensions["E"].width = 16
    sheet.column_dimensions["F"].width = 16
    sheet.column_dimensions["G"].width = 12
    sheet.column_dimensions["H"].width = 12
    sheet["A1"].font = Font(bold=True)
    sheet["J1"].font = Font(bold=True)
    return workbook


def _write_test_station(sheet: OpenpyxlWorksheet, test_station: str) -> None:
    station = str(test_station).strip()
    if not station:
        return
    sheet["B1"] = "测试站别"
    sheet["B1"].font = Font(bold=True)
    sheet["C1"] = station
    sheet["C1"].data_type = "s"
    sheet.column_dimensions["C"].width = max(sheet.column_dimensions["C"].width or 0, 16)


def _sample_number(row: dict[str, str], key: str) -> float | None:
    value = str(row.get(key, "")).strip()
    if not value:
        return None
    try:
        return _finite_or_none(float(value))
    except (TypeError, ValueError):
        return None


def _sample_series(row: dict[str, str], key: str) -> tuple[float, ...]:
    raw = str(row.get(key, "")).strip()
    if not raw:
        return ()
    try:
        # Tokenizes exactly like the previous split(";") loop, but parses the
        # whole per-second spectrum (thousands of points) in one numpy call.
        values = np.asarray(raw.split(";"), dtype=float)
    except ValueError:
        return ()
    if not bool(np.all(np.isfinite(values))):
        return ()
    return tuple(values.tolist())


def _read_designated_second_samples(path: Path) -> dict[float, list[dict[str, Any]]]:
    source = Path(path)
    if not source.is_file():
        return {}
    samples_by_current: dict[float, dict[int, dict[str, Any]]] = {}
    with source.open("r", newline="", encoding="utf-8-sig") as input_file:
        for row in csv.DictReader(input_file):
            target_current_a = _sample_number(row, "target_current_a")
            elapsed_s = _sample_number(row, "point_elapsed_s")
            if target_current_a is None or elapsed_s is None:
                continue
            elapsed_second = max(1, int(round(elapsed_s)))
            wavelengths = _sample_series(row, "spectrum_wavelengths_nm")
            intensities = _sample_series(row, "spectrum_intensities")
            if len(wavelengths) != len(intensities):
                wavelengths = ()
                intensities = ()
            efficiency_percent = _sample_number(row, "efficiency_percent")
            samples_by_second = samples_by_current.setdefault(target_current_a, {})
            samples_by_second[elapsed_second] = {
                "elapsed_second": elapsed_second,
                "power_w": _sample_number(row, "optical_power_w"),
                "efficiency": (
                    efficiency_percent / 100.0
                    if efficiency_percent is not None
                    else None
                ),
                "voltage_v": _sample_number(row, "output_voltage_v"),
                "peak_wavelength_nm": _sample_number(row, "peak_wavelength_nm"),
                "centroid_nm": _sample_number(row, "centroid_nm"),
                "fwhm_nm": _sample_number(row, "fwhm_nm"),
                "pib": _sample_number(row, "pib"),
                "wavelengths_nm": wavelengths,
                "intensities": intensities,
            }
    return {
        current_a: [samples_by_second[second] for second in sorted(samples_by_second)]
        for current_a, samples_by_second in sorted(samples_by_current.items())
    }


def _current_sheet_prefix(current_a: float) -> str:
    return f"{float(current_a):.12g}A"


def _spectrum_current_label(current_a: float) -> str:
    # This header is also the persisted key used to pair spectra with LIV rows.
    # Preserve the current instead of applying a display-only decimal rounding.
    return f"{Decimal(str(float(current_a))):f}A"


def _create_xlsxwriter_formats(
    workbook: XlsxWriterWorkbook,
) -> dict[str, XlsxWriterFormat]:
    return {
        "bold": workbook.add_format({"bold": True}),
        "test_temperature": workbook.add_format({"bold": True, "font_color": "#FF0000"}),
        "result_header": workbook.add_format({"bold": True, "align": "center"}),
        "data_header": workbook.add_format(
            {
                "bold": True,
                "align": "center",
                "valign": "vcenter",
                "bg_color": _DATA_HEADER_COLOR,
            }
        ),
        "integer": workbook.add_format({"num_format": "0"}),
        "number_2": workbook.add_format({"num_format": "0.00"}),
        "number_3": workbook.add_format({"num_format": "0.000"}),
        "number_6": workbook.add_format({"num_format": "0.000000"}),
        "percent_2": workbook.add_format({"num_format": "0.00%"}),
    }


def _require_xlsx_write(
    result: int,
    sheet: XlsxWriterWorksheet,
    row: int,
    column: int,
) -> None:
    # XlsxWriter reports cell limits and other write errors as negative return
    # codes. Let the export fail before replacing a workbook or deleting its CSV.
    if result != 0:
        raise RuntimeError(
            f"Excel 写入失败：{sheet.name} 第 {row + 1} 行第 {column + 1} 列"
            f"（错误代码 {result}）"
        )


def _write_xlsx_number(
    sheet: XlsxWriterWorksheet,
    row: int,
    column: int,
    value: Any,
    cell_format: XlsxWriterFormat,
) -> None:
    number = None if value is None else _finite_or_none(value)
    if number is None:
        result = sheet.write_blank(row, column, None, cell_format)
    else:
        result = sheet.write_number(row, column, number, cell_format)
    _require_xlsx_write(result, sheet, row, column)


@lru_cache(maxsize=1)
def _formatted_grid(raw: bytes) -> tuple[str, ...] | None:
    """Keep one bounded wavelength grid, never readings or workbook data."""
    values = memoryview(raw).cast("d")
    if not all(map(math.isfinite, values)):
        return None
    return tuple(f"{value:.16G}" for value in values)


def _shared_grid(spectra: list[tuple[float, list[float], list[float]]]) -> tuple[str, ...] | None:
    if not spectra or len(spectra[0][1]) > 16_384:
        return None
    # Compare actual double bytes, not a device ID, a digest or rounded values.
    # Even a signed zero or a one-bit calibration change must invalidate reuse.
    raw = array("d", spectra[0][1]).tobytes()
    for _, axis, _ in spectra[1:]:
        if len(axis) != len(spectra[0][1]) or array("d", axis).tobytes() != raw:
            return None
    return _formatted_grid(raw)


class _SpectrumRows:
    """Stream complete numeric rows to XlsxWriter's constant-memory row file.

    The fast path uses XlsxWriter 3.2.9's row internals. Other
    versions and sparse/mixed rows use the regular checked cell writers.
    """

    def __init__(self, sheet: XlsxWriterWorksheet, start: int, width: int, cell_format: XlsxWriterFormat):
        self.sheet = sheet
        self.cell_format = cell_format
        self.last_column = start + width - 1
        self.names = (
            [xl_col_to_name(i) for i in range(start, start + width)]
            if xlsxwriter.__version__ == "3.2.9" and sheet.constant_memory and width > 0
            else []
        )

        self.pairs = list(zip(self.names[::2], self.names[1::2]))

    def try_write(self, row: int, values: list[Any], *, wavelength: str | None = None) -> bool:
        sheet = self.sheet
        width = len(values) if wavelength is None else 2 * len(values)
        if not self.names or width != len(self.names) or row <= sheet.previous_row:
            return False
        if not all(type(v) is float and math.isfinite(v) for v in values):
            return False

        # Headers already set the left edge. Check the furthest cell before
        # flushing. From this point on any failure must abort the whole save.
        _require_xlsx_write(sheet._check_dimensions(row, self.last_column), sheet, row, self.last_column)
        sheet._write_single_row(row)
        sheet._write_row(row, None)
        style = self.cell_format._get_xf_index()
        # Match _xml_number_element exactly, including signed zero and exponents.
        # All XML fields here are generated coordinates, integers or finite floats.
        r = row + 1
        if wavelength is not None:
            cells = "".join(
                f'<c r="{x}{r}" s="{style}"><v>{wavelength}</v></c>'
                f'<c r="{y}{r}" s="{style}"><v>{value:.16G}</v></c>'
                for (x, y), value in zip(self.pairs, values)
            )
        else:
            cells = "".join(
                f'<c r="{name}{r}" s="{style}"><v>{value:.16G}</v></c>'
                for name, value in zip(self.names, values)
            )
        if sheet.fh.write(cells) != len(cells):
            raise OSError(f"Excel 光谱行写入不完整：{sheet.name} 第 {row + 1} 行")
        sheet._xml_end_tag("row")
        return True


def _write_xlsx_test_data_sheet(
    workbook: XlsxWriterWorkbook,
    formats: dict[str, XlsxWriterFormat],
    records_by_current: dict[float, tuple[ExcelTestRecord, list[float], list[float]]],
    test_station: str,
    test_temperature: str,
) -> None:
    sheet = workbook.add_worksheet("测试数据")
    sheet.freeze_panes(2, 0)
    sheet.set_column(0, 3, 12)
    sheet.set_column(4, 5, 16)
    sheet.set_column(6, 8, 12)
    sheet.write(0, 0, "LIV", formats["bold"])
    sheet.write(0, 9, "光谱", formats["bold"])
    if test_station:
        sheet.write(0, 1, "测试站别", formats["bold"])
        sheet.write(0, 2, test_station)
        sheet.set_column(2, 2, 16)
    if test_temperature:
        sheet.write(0, 3, "测试温度", formats["bold"])
        sheet.write(0, 4, test_temperature, formats["test_temperature"])
    sheet.write_row(1, 0, RESULT_HEADERS, formats["result_header"])

    record_items = sorted(records_by_current.items())
    spectra = [
        (current, wavelengths, intensities)
        for current, (_record, wavelengths, intensities) in record_items
        if wavelengths
    ]
    for spectrum_index, (current, _wavelengths, _intensities) in enumerate(spectra):
        spectrum_column = 9 + spectrum_index * 2
        _require_xlsx_write(
            sheet.write(1, spectrum_column, _spectrum_current_label(current)),
            sheet, 1, spectrum_column,
        )
        sheet.set_column(spectrum_column, spectrum_column + 1, 14)

    result_formats = (
        formats["number_3"],
        formats["number_3"],
        formats["number_3"],
        formats["percent_2"],
        formats["number_3"],
        formats["number_3"],
        formats["number_3"],
        formats["percent_2"],
        formats["number_2"],
    )
    # save_test_records already normalized every sample to float. Bind the
    # column offsets, format and writer once for the full-resolution grid.
    columns = [(9 + 2 * i, x, y) for i, (_, x, y) in enumerate(spectra)]
    sample_format = formats["number_6"]
    series = [axis for _, x, y in columns for axis in (x, y)]
    dense_rows = _SpectrumRows(sheet, 9, len(series), sample_format)
    grid = _shared_grid(spectra) if dense_rows.names else None
    if grid is not None:
        series = series[1::2]  # Only intensities vary across this row.
    common_length = min(map(len, series), default=0)
    write_number = sheet.write_number
    isfinite = math.isfinite
    maximum_spectrum_points = max((len(x) for _, x, _ in columns), default=0)
    for data_index in range(max(len(record_items), maximum_spectrum_points)):
        row = data_index + 2
        if data_index < len(record_items):
            record = record_items[data_index][1][0]
            values = (
                record.current_a,
                record.voltage_v,
                record.power_w,
                record.efficiency,
                record.peak_wavelength_nm,
                record.centroid_nm,
                record.fwhm_nm,
                record.pib,
                record.smsr_db,
            )
            for column, (value, cell_format) in enumerate(zip(values, result_formats)):
                _write_xlsx_number(sheet, row, column, value, cell_format)
            if record.current_source:
                sheet.write_comment(row, 0, f"电流来源：{record.current_source}")
        elif data_index < common_length and dense_rows.try_write(
            row, [axis[data_index] for axis in series],
            wavelength=grid[data_index] if grid is not None else None,
        ):
            continue
        for column, wavelengths, intensities in columns:
            if data_index >= len(wavelengths):
                continue
            x, y = wavelengths[data_index], intensities[data_index]
            if isfinite(x) and isfinite(y):
                status = write_number(row, column, x, sample_format)
                if status != 0:
                    _require_xlsx_write(status, sheet, row, column)
                status = write_number(row, column + 1, y, sample_format)
                if status != 0:
                    _require_xlsx_write(status, sheet, row, column + 1)
            else:
                _write_xlsx_number(sheet, row, column, x, sample_format)
                _write_xlsx_number(sheet, row, column + 1, y, sample_format)


def _write_xlsx_session_information(
    workbook: XlsxWriterWorkbook,
    formats: dict[str, XlsxWriterFormat],
    session: Any,
) -> None:
    sheet = workbook.add_worksheet("会话信息")
    sheet.set_column(0, 0, 24)
    sheet.set_column(1, 1, 72)
    test_temperature = _session_test_temperature(session)
    settings = dict(getattr(session, "settings", {}) or {})
    rows = (
        ("出货报告格式版本", EXPORT_WORKBOOK_SCHEMA_VERSION),
        ("会话编号", getattr(session, "session_id", "")),
        ("SN", getattr(session, "sn", "")),
        ("产品型号", getattr(session, "product_model", "")),
        ("批次", getattr(session, "batch", "")),
        ("测试站别", getattr(session, "station", "")),
        ("测试温度", test_temperature),
        ("功率计探头 SN", settings.get("powerMeterSerialNumber", "")),
        ("功率计驱动", settings.get("powerMeterDriverKind", "")),
        ("系数方案", settings.get("powerMeterProfileName", "未记录")),
        ("系数方案版本", settings.get("powerMeterProfileVersion", "")),
        ("功率系数", settings.get("softwareGain", "")),
        ("功率计校准波长 (nm)", settings.get("powerMeterWavelengthNm", "")),
        ("方案条件备注", settings.get("powerMeterProfileNotes", "")),
        ("测试模式", getattr(session, "mode", "")),
        ("开始时间 UTC", getattr(session, "started_at_utc", "")),
        ("结束时间 UTC", getattr(session, "ended_at_utc", "") or ""),
        (
            "流程状态",
            getattr(
                getattr(session, "status", ""),
                "value",
                getattr(session, "status", ""),
            ),
        ),
        ("结束原因", getattr(session, "termination_reason", "")),
        ("安全下电确认", getattr(session, "shutdown_confirmed", "")),
        ("软件版本", getattr(session, "software_version", "")),
        ("算法版本", getattr(session, "calculation_version", "")),
    )
    row = 0
    for label, value in rows:
        sheet.write(row, 0, label, formats["bold"])
        cell_format = formats["test_temperature"] if label == "测试温度" else None
        sheet.write(row, 1, str(value), cell_format)
        row += 1
    row += 1
    sheet.write(row, 0, "测试参数", formats["bold"])
    for key, value in sorted(dict(getattr(session, "settings", {}) or {}).items()):
        if key == "testTemperatureC":
            continue
        if key == "powerStability" and isinstance(value, dict):
            # Full baseline samples belong to JSONL/diagnostic ZIP, not a single
            # Excel cell (32,767 characters). Keep the existing model metadata.
            value = {name: item for name, item in value.items() if name != "backgroundLearning"}
        row += 1
        sheet.write(row, 0, str(key))
        sheet.write(row, 1, str(value))
    row += 2
    sheet.write(row, 0, "设备快照", formats["bold"])
    for device in tuple(getattr(session, "devices", ()) or ()):
        row += 1
        if isinstance(device, dict):
            label = device.get("role", "设备")
            value = " | ".join(
                str(device.get(key, ""))
                for key in ("kind", "resource", "detail")
                if str(device.get(key, "")).strip()
            )
        else:
            label = getattr(device, "role", "设备")
            value = str(device)
        sheet.write(row, 0, str(label))
        sheet.write(row, 1, value)
    sheet.hide()


def _write_xlsx_measurement_attempts(
    workbook: XlsxWriterWorkbook,
    formats: dict[str, XlsxWriterFormat],
    attempts: tuple[Any, ...],
) -> None:
    sheet = workbook.add_worksheet("测量尝试")
    headers = (
        "点序号",
        "目标电流(A)",
        "尝试次数",
        "时间 UTC",
        "数据状态",
        "原因",
        "采用",
        "电压(V)",
        "功率(W)",
        "效率",
        "中心波长(nm)",
        "FWHM(nm)",
        "PIB",
        "SMSR(dB)",
        "判稳窗口(s)",
        "积分时间(us)",
        "光谱文件",
    )
    sheet.freeze_panes(1, 0)
    sheet.set_column(0, len(headers) - 1, 16)
    sheet.set_column(3, 3, 28)
    sheet.set_column(5, 5, 42)
    sheet.set_column(len(headers)-1, len(headers)-1, 42)
    sheet.write_row(0, 0, headers, formats["result_header"])
    for row, attempt in enumerate(attempts, start=1):
        validity = getattr(attempt, "validity", "")
        integration_time_us = getattr(attempt, "integration_time_us", None)
        values = (
            int(getattr(attempt, "sequence_index", 0)) + 1,
            _finite_or_none(getattr(attempt, "target_current_a", math.nan)),
            int(getattr(attempt, "attempt_no", 1)),
            getattr(attempt, "created_at_utc", ""),
            getattr(validity, "value", validity),
            getattr(attempt, "invalid_reason", ""),
            "是" if bool(getattr(attempt, "selected", False)) else "否",
            _finite_or_none(getattr(attempt, "voltage_v", math.nan)),
            _finite_or_none(getattr(attempt, "power_w", math.nan)),
            _finite_or_none(getattr(attempt, "efficiency", math.nan)),
            _finite_or_none(getattr(attempt, "centroid_nm", math.nan)),
            _finite_or_none(getattr(attempt, "fwhm_nm", math.nan)),
            _finite_or_none(getattr(attempt, "pib", math.nan)),
            _finite_or_none(getattr(attempt, "smsr_db", math.nan)),
            _finite_or_none(getattr(attempt, "stable_window_s", math.nan)),
            None if integration_time_us is None else int(integration_time_us),
            getattr(attempt, "spectrum_path", ""),
        )
        sheet.write_row(row, 0, values)
    sheet.hide()


def _write_xlsx_designated_second_sheets(
    workbook: XlsxWriterWorkbook,
    formats: dict[str, XlsxWriterFormat],
    samples_by_current: dict[float, list[dict[str, Any]]],
) -> None:
    summary_formats = (
        formats["integer"],
        formats["number_6"],
        formats["percent_2"],
        formats["number_6"],
        formats["number_6"],
        formats["number_6"],
        formats["number_6"],
        formats["percent_2"],
    )
    for current_a, samples in samples_by_current.items():
        sheet_prefix = _current_sheet_prefix(current_a)
        summary_sheet = workbook.add_worksheet(f"{sheet_prefix}逐秒数据")
        summary_sheet.freeze_panes(1, 0)
        for column, width in enumerate((12, 16, 14, 16, 18, 18, 14, 12)):
            summary_sheet.set_column(column, column, width)
        summary_sheet.autofilter(0, 0, len(samples), len(SECOND_SAMPLE_HEADERS) - 1)
        _require_xlsx_write(
            summary_sheet.write_row(0, 0, SECOND_SAMPLE_HEADERS, formats["data_header"]),
            summary_sheet, 0, 0,
        )
        for row, sample in enumerate(samples, start=1):
            values = (
                sample["elapsed_second"],
                sample["power_w"],
                sample["efficiency"],
                sample["voltage_v"],
                sample["peak_wavelength_nm"],
                sample["centroid_nm"],
                sample["fwhm_nm"],
                sample["pib"],
            )
            for column, (value, cell_format) in enumerate(zip(values, summary_formats)):
                _write_xlsx_number(summary_sheet, row, column, value, cell_format)

        for offset in range(0, len(samples), _SPECTRUM_SAMPLES_PER_SHEET):
            page = offset // _SPECTRUM_SAMPLES_PER_SHEET + 1
            suffix = "" if page == 1 else f"_{page}"
            _write_xlsx_second_spectrum_sheet(
                workbook,
                formats,
                f"{sheet_prefix}光谱数据{suffix}",
                samples[offset:offset + _SPECTRUM_SAMPLES_PER_SHEET],
            )


def _write_xlsx_second_spectrum_sheet(
    workbook: XlsxWriterWorkbook,
    formats: dict[str, XlsxWriterFormat],
    sheet_name: str,
    samples: list[dict[str, Any]],
) -> None:
    spectrum_sheet = workbook.add_worksheet(sheet_name)
    spectrum_sheet.freeze_panes(1, 0)
    for sample_index, sample in enumerate(samples):
        wavelength_column = sample_index * 2
        elapsed_second = sample["elapsed_second"]
        spectrum_sheet.set_column(wavelength_column, wavelength_column, 16)
        spectrum_sheet.set_column(wavelength_column + 1, wavelength_column + 1, 18)
        _require_xlsx_write(
            spectrum_sheet.write(
                0, wavelength_column, f"{elapsed_second}s波长(nm)", formats["data_header"],
            ),
            spectrum_sheet, 0, wavelength_column,
        )
        _require_xlsx_write(
            spectrum_sheet.write(
                0, wavelength_column + 1, f"{elapsed_second}s强度(counts)", formats["data_header"],
            ),
            spectrum_sheet, 0, wavelength_column + 1,
        )
    maximum_spectrum_points = max(
        (len(sample["wavelengths_nm"]) for sample in samples),
        default=0,
    )
    dense_rows = _SpectrumRows(spectrum_sheet, 0, 2 * len(samples), formats["number_3"])
    for point_index in range(maximum_spectrum_points):
        row = point_index + 1
        row_values: list[Any] = []
        for sample in samples:
            wavelengths = sample["wavelengths_nm"]
            if point_index < len(wavelengths):
                row_values.append(round(float(wavelengths[point_index]), 3))
                row_values.append(round(float(sample["intensities"][point_index]), 3))
            else:
                row_values.append(None)
                row_values.append(None)
        # Keep the first data row on the regular path to establish formats.
        if point_index and dense_rows.try_write(row, row_values):
            continue
        # One batched row across every sample's wavelength/intensity
        # column pair. None cells retain the number format and column alignment.
        _require_xlsx_write(
            spectrum_sheet.write_row(row, 0, row_values, formats["number_3"]),
            spectrum_sheet, row, 0,
        )


def _close_test_workbook(workbook: XlsxWriterWorkbook) -> None:
    """Use fast lossless DEFLATE without changing other ZIP users in this process."""
    # XlsxWriter 3.2.9 has no compression option. Bind only this workbook's
    # packager to a private ZipFile factory, keeping the library's assembly,
    # ZIP64 handling and error checks. Never patch module globals across threads.
    if xlsxwriter.__version__ != "3.2.9":
        workbook.close()
        return
    store = getattr(workbook._store_workbook, "__func__", None)
    if not isinstance(store, FunctionType) or store.__globals__.get("ZipFile") is not ZipFile:
        workbook.close()
        return
    with ExitStack() as stack:
        def archive(*args, **kwargs):
            return stack.enter_context(ZipFile(*args, compresslevel=2, **kwargs))

        namespace = {**store.__globals__, "ZipFile": archive}
        local_store = FunctionType(store.__code__, namespace, store.__name__, store.__defaults__, store.__closure__)
        workbook._store_workbook = local_store.__get__(workbook)
        try:
            workbook.close()
        finally:
            del workbook._store_workbook


@contextmanager
def _test_workbook(temporary: Path):
    # Own the output descriptor even when zipfile fails part way through
    # packaging. XlsxWriter otherwise leaves unzipped worksheet files behind.
    try:
        with TemporaryDirectory(prefix="arp-xlsx-") as scratch, temporary.open("wb") as output:
            workbook = XlsxWriterWorkbook(output, {
                "constant_memory": True,
                "strings_to_urls": False,
                "strings_to_formulas": False,
                "tmpdir": scratch,
            })
            try:
                yield workbook
                _close_test_workbook(workbook)
            except Exception:
                # Don't call close() again: it would re-run the failed packager.
                for sheet in workbook.worksheets():
                    handle = getattr(sheet, "row_data_fh", None)
                    if handle is not None:
                        with suppress(OSError):
                            handle.close()
                raise
    except Exception:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def save_test_records(
    path: Path,
    records: Iterable[ExcelTestRecord],
    *,
    session: Any | None = None,
    attempts: Iterable[Any] = (),
    automatic_samples_path: Path | None = None,
) -> Path:
    """Generate a complete current-sorted workbook with XlsxWriter."""
    records_by_current: dict[float, tuple[ExcelTestRecord, list[float], list[float]]] = {}
    for record in records:
        wavelength_values = [float(value) for value in record.wavelength]
        intensity_values = [float(value) for value in record.intensity]
        if len(wavelength_values) != len(intensity_values):
            raise ValueError("波长和强度数据长度必须一致")
        records_by_current[float(record.current_a)] = (record, wavelength_values, intensity_values)
    if not records_by_current:
        raise ValueError("至少需要一个测试记录")

    test_stations = {
        str(record.test_station).strip()
        for record, _wavelength, _intensity in records_by_current.values()
        if str(record.test_station).strip()
    }
    if len(test_stations) > 1:
        raise ValueError("同一测试文件中的测试站别必须一致")

    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    attempt_values = tuple(attempts)
    samples_by_current = (
        _read_designated_second_samples(automatic_samples_path)
        if automatic_samples_path is not None
        else {}
    )
    temporary = target.with_name(f".{target.stem}.tmp.xlsx")
    temporary.unlink(missing_ok=True)
    with _test_workbook(temporary) as workbook:
        formats = _create_xlsxwriter_formats(workbook)
        _write_xlsx_test_data_sheet(
            workbook,
            formats,
            records_by_current,
            next(iter(test_stations)) if test_stations else "",
            _session_test_temperature(session),
        )
        if session is not None:
            _write_xlsx_session_information(workbook, formats, session)
        if attempt_values:
            _write_xlsx_measurement_attempts(workbook, formats, attempt_values)
        _write_xlsx_designated_second_sheets(workbook, formats, samples_by_current)

    try:
        _replace_file_with_retry(temporary, target)
    except PermissionError as exc:
        raise RuntimeError(
            f"Excel 文件暂时被占用，无法更新 {target.name}；"
            f"完整临时文件已保留：{temporary}"
        ) from exc
    return target


def append_test_record(path: Path, record: ExcelTestRecord) -> None:
    wavelength_values = [float(value) for value in record.wavelength]
    intensity_values = [float(value) for value in record.intensity]
    if len(wavelength_values) != len(intensity_values):
        raise ValueError("波长和强度数据长度必须一致")

    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    workbook = (
        load_workbook(target)
        if target.exists()
        else _create_openpyxl_workbook()
    )
    sheet = workbook[workbook.sheetnames[0]]
    _ensure_result_headers(sheet)
    existing_station = str(sheet["C1"].value or "").strip() if sheet["B1"].value == "测试站别" else ""
    record_station = str(record.test_station).strip()
    if existing_station and record_station and existing_station != record_station:
        workbook.close()
        raise ValueError("同一测试文件中的测试站别必须一致")
    _write_test_station(sheet, record_station or existing_station)

    result_by_current: dict[float, tuple[float | None, ...]] = {}
    current_comments = {}
    row = 3
    while sheet.cell(row=row, column=1).value is not None:
        current = float(sheet.cell(row=row, column=1).value)
        current_comments[current] = sheet.cell(row=row, column=1).comment
        result_by_current[current] = tuple(sheet.cell(row=row, column=column).value for column in range(1, 10))
        row += 1
    previous_result_end_row = row - 1
    result_by_current[float(record.current_a)] = (
        record.current_a,
        record.voltage_v,
        record.power_w,
        record.efficiency,
        record.peak_wavelength_nm,
        record.centroid_nm,
        record.fwhm_nm,
        record.pib,
        record.smsr_db,
    )

    current_comments[float(record.current_a)] = (
        Comment(f"电流来源：{record.current_source}", "Power Test") if record.current_source else None
    )
    for clear_row in range(3, previous_result_end_row + 1):
        sheet.cell(row=clear_row, column=1).comment = None
        for column in range(1, 10):
            sheet.cell(row=clear_row, column=column).value = None
    for result_row, current in enumerate(sorted(result_by_current), start=3):
        sheet.cell(row=result_row, column=1).comment = current_comments[current]
        for column, value in enumerate(result_by_current[current], start=1):
            sheet.cell(row=result_row, column=column, value=_finite_or_none(value) if value is not None else None)
        for column in (1, 2, 3, 5, 6, 7):
            sheet.cell(row=result_row, column=column).number_format = "0.000"
        for column in (4, 8):
            sheet.cell(row=result_row, column=column).number_format = "0.00%"
        sheet.cell(row=result_row, column=9).number_format = "0.00"

    spectra_by_current: dict[float, list[tuple[float | None, float | None]]] = {}
    previous_max_row = sheet.max_row
    previous_max_column = sheet.max_column
    for spectrum_column in range(10, previous_max_column + 1, 2):
        label = sheet.cell(row=2, column=spectrum_column).value
        if label is None:
            continue
        match = re.fullmatch(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*A\s*", str(label), re.IGNORECASE)
        if match is None:
            continue
        current = float(match.group(1))
        points: list[tuple[float | None, float | None]] = []
        for spectrum_row in range(3, previous_max_row + 1):
            wavelength_nm = sheet.cell(row=spectrum_row, column=spectrum_column).value
            intensity = sheet.cell(row=spectrum_row, column=spectrum_column + 1).value
            if wavelength_nm is None and intensity is None:
                continue
            points.append((wavelength_nm, intensity))
        spectra_by_current[current] = points
    if wavelength_values:
        spectra_by_current[float(record.current_a)] = list(zip(wavelength_values, intensity_values))
    else:
        spectra_by_current.pop(float(record.current_a), None)

    for clear_row in range(2, previous_max_row + 1):
        for column in range(10, previous_max_column + 1):
            sheet.cell(row=clear_row, column=column).value = None
    sheet["J1"] = "光谱"
    for spectrum_index, current in enumerate(sorted(spectra_by_current)):
        spectrum_column = 10 + spectrum_index * 2
        sheet.cell(row=2, column=spectrum_column, value=_spectrum_current_label(current))
        sheet.column_dimensions[sheet.cell(row=1, column=spectrum_column).column_letter].width = 14
        sheet.column_dimensions[sheet.cell(row=1, column=spectrum_column + 1).column_letter].width = 14
        for spectrum_row, (wavelength_nm, intensity) in enumerate(spectra_by_current[current], start=3):
            sheet.cell(row=spectrum_row, column=spectrum_column, value=_finite_or_none(wavelength_nm) if wavelength_nm is not None else None)
            sheet.cell(row=spectrum_row, column=spectrum_column + 1, value=_finite_or_none(intensity) if intensity is not None else None)
            sheet.cell(row=spectrum_row, column=spectrum_column).number_format = "0.000000"
            sheet.cell(row=spectrum_row, column=spectrum_column + 1).number_format = "0.000000"

    _save_openpyxl_workbook_atomically(workbook, target)
