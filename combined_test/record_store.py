"""Session facts persisted to JSONL and materialized to Excel."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from .excel_export import ExcelTestRecord, build_test_workbook_path, reserve_test_workbook_path
from .session_journal import SessionJournal


APP_VERSION = "1.0.0"
CALCULATION_VERSION = "2026-12-11"


class SessionStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    STOPPED_BY_OPERATOR = "stopped_by_operator"
    ABORTED_SAFELY = "aborted_safely"
    SHUTDOWN_UNCONFIRMED = "shutdown_unconfirmed"


class AttemptValidity(str, Enum):
    VALID = "valid"
    SATURATED = "saturated"
    WEAK_SIGNAL = "weak_signal"
    MISSING = "missing"
    DEVICE_ERROR = "device_error"
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class DeviceSnapshot:
    role: str
    kind: str = ""
    resource: str = ""
    detail: str = ""
    settings: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class TestSession:
    """Session metadata kept only for the lifetime of the running app."""

    session_id: str
    sn: str
    station: str
    product_model: str
    batch: str
    mode: str
    started_at_utc: str
    ended_at_utc: str | None
    status: SessionStatus
    termination_reason: str
    shutdown_confirmed: bool | None
    settings: Mapping[str, Any]
    devices: tuple[Mapping[str, Any], ...]
    software_version: str
    calculation_version: str
    workbook_path: Path


@dataclass(frozen=True)
class MeasurementAttempt:
    attempt_id: str
    session_id: str
    point_id: str
    sequence_index: int
    target_current_a: float
    attempt_no: int
    created_at_utc: str
    validity: AttemptValidity
    invalid_reason: str
    selected: bool
    current_a: float
    actual_current_a: float
    voltage_raw_v: float
    voltage_v: float
    power_w: float
    efficiency: float
    peak_wavelength_nm: float
    centroid_nm: float
    fwhm_nm: float
    pib: float
    smsr_db: float
    stable_span_w: float
    stability_percent: float
    stability_limit_percent: float
    stable_window_s: float
    integration_time_us: int | None
    spectrum_path: str = ""
    power_stability: Mapping[str, Any] | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _started_at_utc(started_at: datetime) -> str:
    local_time = started_at if started_at.tzinfo is not None else started_at.astimezone()
    return local_time.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _device_payload(devices: tuple[DeviceSnapshot, ...]) -> tuple[Mapping[str, Any], ...]:
    return tuple(
        {
            "role": device.role,
            "kind": device.kind,
            "resource": device.resource,
            "detail": device.detail,
            "settings": dict(device.settings or {}),
        }
        for device in devices
    )


@runtime_checkable
class RecordStore(Protocol):
    workbook_path: Path | None
    pending_records: dict[float, ExcelTestRecord]
    recorded_currents: set[float]
    current_session: TestSession | None

    def begin_session(
        self,
        output_dir: Path,
        sn: str,
        started_at: datetime,
        *,
        test_station: str = "",
        reset: bool = True,
        mode: str = "manual",
        product_model: str = "",
        batch: str = "",
        settings: Mapping[str, Any] | None = None,
        devices: tuple[DeviceSnapshot, ...] = (),
    ) -> Path: ...

    def queue(self, record: ExcelTestRecord, **details: Any) -> None: ...

    def discard_pending(self, current_a: float) -> None: ...

    def unsaved_records(self) -> tuple[ExcelTestRecord, ...]: ...

    def snapshot(self) -> tuple[ExcelTestRecord, ...]: ...

    def mark_saved(self, records: tuple[ExcelTestRecord, ...]) -> None: ...


class SessionRecordStore:
    """Keep the active test in memory and durably journal accepted facts."""

    def __init__(self, journal_root: Path | None = None) -> None:
        self.workbook_path: Path | None = None
        self.journal_path: Path | None = None
        self.pending_records: dict[float, ExcelTestRecord] = {}
        self.recorded_currents: set[float] = set()
        self.exported_currents: set[float] = set()
        self.current_session: TestSession | None = None
        self.planned_currents: tuple[float, ...] = ()
        self._unplanned_indices: dict[float, int] = {}
        self._attempts: list[MeasurementAttempt] = []
        self._journal = None if journal_root is None else SessionJournal(journal_root)

    def begin_session(
        self,
        output_dir: Path,
        sn: str,
        started_at: datetime,
        *,
        test_station: str = "",
        reset: bool = True,
        mode: str = "manual",
        product_model: str = "",
        batch: str = "",
        settings: Mapping[str, Any] | None = None,
        devices: tuple[DeviceSnapshot, ...] = (),
    ) -> Path:
        if not reset and self.current_session is not None:
            return self.current_session.workbook_path
        session_id = str(uuid.uuid4())
        workbook_path = reserve_test_workbook_path(
            build_test_workbook_path(output_dir, sn, started_at, test_station), session_id,
        )
        session = TestSession(
            session_id=session_id,
            sn=str(sn),
            station=str(test_station),
            product_model=str(product_model),
            batch=str(batch),
            mode=str(mode),
            started_at_utc=_started_at_utc(started_at),
            ended_at_utc=None,
            status=SessionStatus.RUNNING,
            termination_reason="",
            shutdown_confirmed=None,
            settings=dict(settings or {}),
            devices=_device_payload(devices),
            software_version=APP_VERSION,
            calculation_version=CALCULATION_VERSION,
            workbook_path=workbook_path,
        )
        if reset:
            self.pending_records.clear()
            self.recorded_currents.clear()
            self.exported_currents.clear()
            self._attempts.clear()
            self._unplanned_indices.clear()
            self.planned_currents = ()
        self.journal_path = None if self._journal is None else self._journal.begin(session)
        self.current_session = session
        self.workbook_path = workbook_path
        return workbook_path

    def configure_sequence(self, currents: tuple[float, ...]) -> None:
        self.planned_currents = tuple(float(current) for current in currents)

    def retarget_workbook(self, output_dir: Path) -> Path:
        session = self.current_session
        if session is None:
            raise RuntimeError("当前没有可重新生成的测试会话")
        started_at = datetime.fromisoformat(session.started_at_utc).astimezone()
        workbook_path = build_test_workbook_path(
            Path(output_dir),
            session.sn,
            started_at,
            session.station,
        )
        workbook_path = reserve_test_workbook_path(workbook_path, session.session_id)
        if self._journal is not None:
            self._journal.append(
                {
                    "type": "excel_retargeted",
                    "workbookPath": workbook_path,
                }
            )
        self.current_session = replace(session, workbook_path=workbook_path)
        self.workbook_path = workbook_path
        return workbook_path

    def retarget_manual_session(
        self,
        output_dir: Path,
        sn: str,
        test_station: str,
        *,
        settings: Mapping[str, Any] | None = None,
    ) -> Path:
        """Apply the operator's latest save metadata to a pending manual point."""

        session = self.current_session
        if session is None or session.mode != "manual":
            raise RuntimeError("当前没有可保存的手动测试会话")
        started_at = datetime.fromisoformat(session.started_at_utc).astimezone()
        workbook_path = build_test_workbook_path(
            Path(output_dir),
            str(sn),
            started_at,
            str(test_station),
        )
        workbook_path = reserve_test_workbook_path(workbook_path, session.session_id)
        updated_session = replace(
            session,
            sn=str(sn),
            station=str(test_station),
            settings=dict(settings if settings is not None else session.settings),
            workbook_path=workbook_path,
        )
        destination_changed = (
            session.sn != updated_session.sn
            or session.station != updated_session.station
            or session.workbook_path != workbook_path
        )
        if self._journal is not None and destination_changed:
            self._journal.append(
                {
                    "type": "manual_destination_updated",
                    "sn": updated_session.sn,
                    "station": updated_session.station,
                    "workbookPath": workbook_path,
                }
            )
        for current, record in self.pending_records.items():
            if record.test_station != updated_session.station:
                self.pending_records[current] = replace(record, test_station=updated_session.station)
        self.current_session = updated_session
        self.workbook_path = workbook_path
        return workbook_path

    def _sequence_index(self, current_a: float) -> int:
        current = float(current_a)
        for index, planned in enumerate(self.planned_currents):
            if math.isclose(current, planned, rel_tol=0.0, abs_tol=1e-9):
                return index
        return self._unplanned_indices.setdefault(current, len(self.planned_currents) + len(self._unplanned_indices))

    def _next_attempt_number(self, point_id: str) -> int:
        return 1 + sum(attempt.point_id == point_id for attempt in self._attempts)

    def _deselect_point_attempts(self, point_id: str) -> None:
        self._attempts = [
            replace(attempt, selected=False)
            if attempt.point_id == point_id and attempt.selected
            else attempt
            for attempt in self._attempts
        ]

    def queue(
        self,
        record: ExcelTestRecord,
        *,
        actual_current_a: float = math.nan,
        voltage_raw_v: float = math.nan,
        stable_span_w: float = math.nan,
        stability_percent: float = math.nan,
        stability_limit_percent: float = math.nan,
        stable_window_s: float = math.nan,
        integration_time_us: int | None = None,
        power_stability: Mapping[str, Any] | None = None,
    ) -> None:
        session = self.current_session
        if session is None:
            raise RuntimeError("请先创建测试会话")
        current = float(record.current_a)
        sequence_index = self._sequence_index(current)
        point_id = f"{session.session_id}:{sequence_index}"
        attempt = MeasurementAttempt(
            attempt_id=str(uuid.uuid4()),
            session_id=session.session_id,
            point_id=point_id,
            sequence_index=sequence_index,
            target_current_a=current,
            attempt_no=self._next_attempt_number(point_id),
            created_at_utc=utc_now_iso(),
            validity=AttemptValidity.VALID,
            invalid_reason="",
            selected=True,
            current_a=current,
            actual_current_a=actual_current_a,
            voltage_raw_v=voltage_raw_v,
            voltage_v=record.voltage_v,
            power_w=record.power_w,
            efficiency=record.efficiency,
            peak_wavelength_nm=record.peak_wavelength_nm,
            centroid_nm=record.centroid_nm,
            fwhm_nm=record.fwhm_nm,
            pib=record.pib,
            smsr_db=record.smsr_db,
            stable_span_w=stable_span_w,
            stability_percent=stability_percent,
            stability_limit_percent=stability_limit_percent,
            stable_window_s=stable_window_s,
            integration_time_us=integration_time_us,
            power_stability=power_stability,
        )
        if self._journal is not None:
            self._journal.append(
                {
                    "type": "point_committed",
                    "attempt": attempt,
                    "record": record,
                }
            )
        self._deselect_point_attempts(point_id)
        self._attempts.append(attempt)
        self.pending_records[current] = record
        self.recorded_currents.add(current)
        self.exported_currents.discard(current)

    def record_stability_diagnostic(self, current_a: float, diagnostic: Mapping[str, Any]) -> None:
        """Persist decisions from the automation worker, never the reader callback."""
        if self._journal is not None and self.current_session is not None:
            self._journal.append({"type": "power_stability", "current_a": current_a,
                                  "created_at_utc": utc_now_iso(), "diagnostic": diagnostic})

    def record_invalid_attempt(
        self,
        current_a: float,
        validity: AttemptValidity,
        reason: str,
        **_spectrum: Any,
    ) -> MeasurementAttempt | None:
        session = self.current_session
        if session is None:
            return None
        current = float(current_a)
        sequence_index = self._sequence_index(current)
        point_id = f"{session.session_id}:{sequence_index}"
        attempt = MeasurementAttempt(
            attempt_id=str(uuid.uuid4()),
            session_id=session.session_id,
            point_id=point_id,
            sequence_index=sequence_index,
            target_current_a=current,
            attempt_no=self._next_attempt_number(point_id),
            created_at_utc=utc_now_iso(),
            validity=validity,
            invalid_reason=str(reason),
            selected=False,
            current_a=current,
            actual_current_a=math.nan,
            voltage_raw_v=math.nan,
            voltage_v=math.nan,
            power_w=math.nan,
            efficiency=math.nan,
            peak_wavelength_nm=math.nan,
            centroid_nm=math.nan,
            fwhm_nm=math.nan,
            pib=math.nan,
            smsr_db=math.nan,
            stable_span_w=math.nan,
            stability_percent=math.nan,
            stability_limit_percent=math.nan,
            stable_window_s=math.nan,
            integration_time_us=_spectrum.get("integration_time_us"),
        )
        if self._journal is not None:
            self._journal.append({"type": "attempt_rejected", "attempt": attempt})
        self._attempts.append(attempt)
        return attempt

    def append_latest_invalid_attempt_reason(self, current_a: float, detail: str) -> bool:
        """Attach shutdown/driver diagnostics to the latest archived attempt."""

        session = self.current_session
        diagnostic = str(detail).strip()
        if session is None or not diagnostic:
            return False
        current = float(current_a)
        for index in range(len(self._attempts) - 1, -1, -1):
            attempt = self._attempts[index]
            if attempt.session_id != session.session_id or attempt.validity == AttemptValidity.VALID:
                continue
            if not math.isclose(
                attempt.target_current_a,
                current,
                rel_tol=0.0,
                abs_tol=1e-9,
            ):
                continue
            separator = "；" if attempt.invalid_reason else ""
            updated_attempt = replace(
                attempt,
                invalid_reason=f"{attempt.invalid_reason}{separator}{diagnostic}",
            )
            if self._journal is not None:
                self._journal.append(
                    {
                        "type": "attempt_diagnostic",
                        "attemptId": attempt.attempt_id,
                        "detail": diagnostic,
                    }
                )
            self._attempts[index] = updated_attempt
            return True
        return False

    def discard_pending(self, current_a: float) -> None:
        if float(current_a) not in self.recorded_currents:
            self.pending_records.pop(float(current_a), None)

    def unsaved_records(self) -> tuple[ExcelTestRecord, ...]:
        return tuple(
            sorted(
                (
                    record
                    for current, record in self.pending_records.items()
                    if current not in self.exported_currents
                ),
                key=lambda record: record.current_a,
            )
        )

    def snapshot(self) -> tuple[ExcelTestRecord, ...]:
        return tuple(sorted(self.pending_records.values(), key=lambda record: record.current_a))

    def mark_saved(self, records: tuple[ExcelTestRecord, ...]) -> None:
        saved_currents: list[float] = []
        for saved_record in records:
            current_record = self.pending_records.get(float(saved_record.current_a))
            if current_record == saved_record:
                current = float(saved_record.current_a)
                saved_currents.append(current)
        if saved_currents and self._journal is not None:
            self._journal.append(
                {"type": "excel_materialized", "currentsA": saved_currents}
            )
        self.exported_currents.update(saved_currents)

    def list_attempts(
        self,
        session_id: str,
        *,
        selected_only: bool = False,
    ) -> tuple[MeasurementAttempt, ...]:
        return tuple(
            attempt
            for attempt in self._attempts
            if attempt.session_id == session_id and (not selected_only or attempt.selected)
        )

    def complete_session(
        self,
        status: SessionStatus,
        reason: str,
        *,
        shutdown_confirmed: bool | None,
    ) -> None:
        if self.current_session is None:
            return
        completed_session = replace(
            self.current_session,
            ended_at_utc=utc_now_iso(),
            status=status,
            termination_reason=str(reason),
            shutdown_confirmed=shutdown_confirmed,
        )
        if self._journal is not None:
            self._journal.append(
                {"type": "session_completed", "session": completed_session}
            )
        self.current_session = completed_session
