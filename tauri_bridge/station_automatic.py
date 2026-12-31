"""Automatic-test lifecycle for a single station."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns
from typing import Any, Callable

from combined_test.spectrum_math import prepare_spectrum_analysis
from combined_test.power_plateau import ALGORITHM, ENTRY_S, power_confirmation_s
from combined_test.aging_archive import AgingArchive
from combined_test.automation import (
    AgingSchedule,
    AutomaticCurrentPoint,
    AutomaticTestOrchestrator,
    AutomaticTestSettings,
    AutomaticTestState,
    SERIAL_RAMP_INTERVAL_S,
    SERIAL_RAMP_STEP_A,
    StableHoldTimer,
    ORDINARY_AUTO_POST_STABLE_DELAY_S,
    MIN_POWER_SUPPLY_COMMAND_INTERVAL_S,
    automatic_post_stable_delay_s,
    build_custom_hold_ramp_currents,
    build_ramp_down_currents,
    build_test_currents,
    validate_automatic_test_settings,
)
from combined_test.automatic_samples import (
    AutomaticSampleRecorder,
    AutomaticSecondSample,
    automatic_sample_path,
)
from combined_test.core import WavelengthStabilityDetector
from combined_test.az_power_supply import AzPowerSupply
from combined_test.cotek_power_supply import CotekPowerSupply
from combined_test.device_interfaces import PowerSupply
from combined_test.excel_export import ExcelTestRecord, save_aging_records, save_test_records
from combined_test.models import PowerMeterReading, SpectrumFrame
from combined_test.record_store import AttemptValidity, SessionStatus
from combined_test.runtime_logging import get_runtime_logger
from combined_test.session_journal import SessionJournalError
from combined_test.spectrum_math import calculate_pib, pib_band_error
from combined_test.tdk_power_supply import compensate_tdk_output_voltage

from .export_queue import ExportTask
from .power_point import PowerAdvanceBlocked, PowerPoint
from .station_support import (
    AGING_HOLD_DURATION_S,
    AGING_POWER_SAMPLE_INTERVAL_S,
    AGING_RAMP_INTERVAL_S,
    AGING_TEST_SCRIPT_ID,
    TIMED_AGING_SCRIPT_ID,
    aging_record_times_s,
    AUTOMATIC_PAUSE_ACTIONS,
    BUILTIN_TEST_SCRIPTS,
    SERIAL_SUPPLY_KINDS,
    VERIFIED_SHUTDOWN_SUPPLY_KINDS,
    AutomaticPointQualityError,
    AutomaticPointRetry,
)


_LOGGER = get_runtime_logger("station_automatic")

STANDARD_WAVELENGTH_STABILITY_TOLERANCE_NM = 0.2
STANDARD_TEST_STABILITY_WINDOW_S = 5.0
RELAXED_STABILITY_CURRENT_A = 2.0
RELAXED_WAVELENGTH_STABILITY_TOLERANCE_NM = 0.5


@dataclass
class _AutomaticPointBudget:
    deadline: float


def automatic_voltage_read_delay_s(power_supply_kind: str, index: int, point_count: int, *, ophir_1500w=False) -> float:
    """Serial supplies read immediately after stability."""
    if power_supply_kind in SERIAL_SUPPLY_KINDS:
        return 0.0
    delay = automatic_post_stable_delay_s(index, point_count)
    return ORDINARY_AUTO_POST_STABLE_DELAY_S if ophir_1500w else delay


def automatic_wavelength_stability_tolerance_nm(current_a: float | None) -> float:
    """Use a wider centroid tolerance for positive points through 2 A."""
    if current_a is not None and 0.0 < float(current_a) <= RELAXED_STABILITY_CURRENT_A + 1e-9:
        return RELAXED_WAVELENGTH_STABILITY_TOLERANCE_NM
    return STANDARD_WAVELENGTH_STABILITY_TOLERANCE_NM


def automatic_power_stability_span_limit_w(
    current_a: float | None, driver_kind: str = "",
) -> float | None:
    """All meters/currents use relative deviation and fitted drift, never span."""
    return None


def automatic_stability_window_s(
    selected_script_id: Any,
    configured_window_s: Any,
) -> float:
    """Use a five-second wavelength window for the standard test."""
    if str(selected_script_id).strip() == "standard":
        return STANDARD_TEST_STABILITY_WINDOW_S
    return float(configured_window_s)


def automatic_power_stability_window_s(
    selected_script_id: Any,
    configured_window_s: Any,
    current_a: float | None,
    *, ophir_1500w: bool = False,
) -> float:
    """Use the live probe's confirmation regardless of the current setpoint."""
    return power_confirmation_s(ophir_1500w)


class AgingWriteUncertain(RuntimeError):
    """An attempted CH341 write failed after all command gates passed."""


class StationAutomaticMixin:
    def _begin_recording_session(self, settings: AutomaticTestSettings) -> Path:
        started_at = datetime.now()
        run_context = self.automatic_run_context or {}
        workbook_path = self.record_store.begin_session(
            Path(str(self.configuration["outputDir"])),
            str(self.configuration["sn"]),
            started_at,
            test_station=str(self.configuration["station"]),
            mode="automatic",
            product_model=str(self.configuration.get("productModel", "")),
            batch=str(self.configuration.get("batch", "")),
            settings={
                **self._recording_configuration(), "powerStability": {"algorithm": ALGORITHM},
                "initialCurrentA": settings.initial_current_a,
                "currentStepA": settings.current_step_a,
                "rampDownStepA": settings.ramp_down_step_a,
                "rampDownIntervalS": settings.ramp_down_interval_s,
                "testTemperatureC": run_context.get("testTemperatureC", self.configuration["testTemperatureC"]),
            },
            devices=self._device_snapshots(),
        )
        self.record_store.configure_sequence(self.automatic.currents)
        self._close_automatic_sample_recorder()
        self.automatic_sample_path = ""
        # The one-second trace belongs to serial-supply custom-hold plans. CH341
        # must never run this extra polling path.
        if self.power_supply_kind not in SERIAL_SUPPLY_KINDS or settings.current_plan_mode != "custom":
            return workbook_path
        sample_path = automatic_sample_path(workbook_path)
        self.automatic_sample_recorder = AutomaticSampleRecorder(sample_path)
        self.automatic_sample_path = str(sample_path)
        return workbook_path

    def _close_automatic_sample_recorder(self) -> None:
        recorder = self.automatic_sample_recorder
        self.automatic_sample_recorder = None
        if recorder is not None:
            try:
                recorder.close()
            except Exception as exc:
                if not (self.automatic.settings and self.automatic.settings.aging_record_times_s):
                    raise
                self.export_status = "failed"
                self.export_error = f"老化 CSV 保存失败：{exc}"
                self.notify("error", "老化 CSV 保存失败", str(exc))
                raise

    def _start_emergency_ramp_down(self, reason: str) -> None:
        """Start physical shutdown independently of Excel or acquisition callbacks."""
        with self._emergency_ramp_thread_lock:
            current = self._emergency_ramp_thread
            if current is not None and current.is_alive():
                return

            self.command_safety.begin_stop()

            def run() -> None:
                try:
                    self.safe_ramp_down()
                except Exception as exc:
                    self.notify("error", "安全下电失败", f"{reason}：{exc}")
                finally:
                    self.command_safety.end_stop()

            self._emergency_ramp_thread = threading.Thread(
                target=run,
                name="emergency-ramp",
                daemon=True,
            )
            self._emergency_ramp_thread.start()

    def _schedule_pause_safety_timeout(self) -> None:
        settings = self.automatic.settings
        timeout_s = 0.0 if settings is None else settings.pause_ramp_down_timeout_s
        if timeout_s <= 0.0:
            return
        generation = self._automatic_pause_generation

        def wait_for_timeout() -> None:
            if self._automatic_resume.wait(timeout_s):
                return
            with self._automatic_pause_lock:
                if (generation != self._automatic_pause_generation
                        or self.automatic.state != AutomaticTestState.PAUSED
                        or self._automatic_stop.is_set()):
                    return
                self.automatic_terminal_reason = "暂停等待超时"
                self.request_emergency_stop(self.automatic_terminal_reason)

        threading.Thread(
            target=wait_for_timeout,
            name="pause-safety",
            daemon=True,
        ).start()

    def _set_automatic_pause(
        self,
        reason: str,
        *,
        kind: str,
        hold_current: bool,
        retry_point: bool,
    ) -> None:
        with self._automatic_pause_lock:
            if self._automatic_stop.is_set() or self.automatic.state == AutomaticTestState.RAMPING_DOWN:
                return
            self._automatic_pause_generation += 1
            now = datetime.now(timezone.utc)
            settings = self.automatic.settings
            timeout_s = 0.0 if settings is None else settings.pause_ramp_down_timeout_s
            self.automatic_pause_kind = kind
            self.automatic_pause_started_at_utc = now.isoformat(timespec="milliseconds")
            self.automatic_pause_deadline_at_utc = (
                None
                if timeout_s <= 0.0
                else datetime.fromtimestamp(now.timestamp() + timeout_s, timezone.utc).isoformat(
                    timespec="milliseconds"
                )
            )
            self.automatic_pause_actions = AUTOMATIC_PAUSE_ACTIONS.get(
                kind,
                ("retry_point", "safe_end"),
            )
            self._automatic_retry_requested = retry_point
            self._automatic_retry_reason = str(reason)
            self._automatic_pause_holds_current = bool(hold_current)
            self.automatic.pause(reason)
            self.automatic_detail = f"已暂停：{reason}"
            self._automatic_resume.clear()
            self._schedule_pause_safety_timeout()

    def _clear_automatic_pause(self) -> None:
        self.automatic_pause_kind = None
        self.automatic_pause_started_at_utc = None
        self.automatic_pause_deadline_at_utc = None
        self.automatic_pause_actions = ()

    def _request_automatic_point_retry(
        self,
        validity: AttemptValidity,
        reason: str,
        *,
        hold_current: bool = False,
        pause_kind: str | None = None,
    ) -> None:
        if self.automatic.state in {
            AutomaticTestState.IDLE,
            AutomaticTestState.COMPLETED,
            AutomaticTestState.RAMPING_DOWN,
        }:
            return
        if not self._automatic_retry_requested:
            current_a = self.automatic.current_a
            if current_a is not None:
                try:
                    self.record_store.record_invalid_attempt(
                        current_a,
                        validity,
                        reason,
                        integration_time_us=int(self.configuration["integrationTimeUs"]),
                    )
                except SessionJournalError as exc:
                    self._set_automatic_pause(
                        str(exc),
                        kind="record_persistence_failed",
                        hold_current=False,
                        retry_point=True,
                    )
                    return
        resolved_kind = pause_kind
        if resolved_kind is None:
            resolved_kind = (
                "spectrum_saturated"
                if validity == AttemptValidity.SATURATED
                else "measurement_timeout"
                if validity == AttemptValidity.TIMEOUT
                else "device_error"
            )
        self._set_automatic_pause(
            reason,
            kind=resolved_kind,
            hold_current=hold_current,
            retry_point=True,
        )

    def _write_automatic_second_sample(
        self,
        *,
        point_index: int,
        elapsed_s: float,
        target_current_a: float,
    ) -> None:
        recorder = self.automatic_sample_recorder
        if recorder is None or self.power_supply_kind not in SERIAL_SUPPLY_KINDS:
            return
        errors: list[str] = []
        output_voltage_raw_v: float | None = None
        output_voltage_v: float | None = None
        supply = self._require_power_supply()
        try:
            with self._supply_io_lock:
                self.latest_power_supply_output_current_a = None
                output_current_a = float(supply.read_output_current())
                self.latest_power_supply_output_current_a = (
                    output_current_a if math.isfinite(output_current_a) else None
                )
                self._last_live_current_read_at = time.monotonic()
                output_voltage_raw_v = float(supply.read_output_voltage())
            output_voltage_v = (compensate_tdk_output_voltage(output_voltage_raw_v, output_current_a)
                                if self.power_supply_kind == "tdk" else output_voltage_raw_v)
        except Exception as exc:
            output_current_a = None
            errors.append(f"电流/电压读取失败：{exc}")
        with self._lock:
            power = self.latest_power
            frame = self.latest_spectrum
        stats = None if frame is None else frame.stats
        pib = None
        if frame is not None:
            try:
                pib = calculate_pib(
                    frame.wavelength,
                    frame.intensity,
                    center_nm=float(self.configuration.get("pibCenterWavelengthNm", 976.0)),
                    half_range_nm=float(self.configuration.get("pibHalfRangeNm", 1.5)),
                )
                if not math.isfinite(pib):
                    pib = None
                    errors.append(self._pib_error(frame) or "PIB 数据无效")
            except Exception as exc:
                errors.append(f"PIB 计算失败：{exc}")
        recorder.write(
            AutomaticSecondSample(
                point_index=point_index,
                point_elapsed_s=elapsed_s,
                target_current_a=target_current_a,
                output_current_a=output_current_a,
                output_voltage_raw_v=output_voltage_raw_v,
                output_voltage_v=output_voltage_v,
                optical_power_w=None if power is None else power.power_w,
                peak_wavelength_nm=None if stats is None else stats.peak_wavelength_nm,
                centroid_nm=None if stats is None else stats.centroid_nm,
                fwhm_nm=None if stats is None else stats.fwhm_nm,
                pib=pib,
                spectrum_wavelengths_nm=() if frame is None else tuple(float(v) for v in frame.wavelength),
                spectrum_intensities=() if frame is None else tuple(float(v) for v in frame.intensity),
                error="；".join(errors),
            )
        )

    def _await_automatic_resume(self, *, refresh_current: bool = True) -> float | None:
        if self._automatic_stop.is_set():
            return None
        if refresh_current:
            self._refresh_live_power_supply_current()
        if self._automatic_resume.is_set():
            if self._automatic_retry_requested:
                self._automatic_retry_requested = False
                raise AutomaticPointRetry(
                    self._automatic_retry_reason or "重试当前测试点"
                )
            return 0.0
        paused_at = time.monotonic()
        while not self._automatic_resume.is_set():
            if self._automatic_stop.wait(0.05):
                return None
            if refresh_current:
                self._refresh_live_power_supply_current()
        paused_duration = time.monotonic() - paused_at
        if self._automatic_stop.is_set():
            return None
        if self._automatic_retry_requested:
            self._automatic_retry_requested = False
            raise AutomaticPointRetry(self._automatic_retry_reason or "重试当前测试点")
        return paused_duration

    def _wait_automatic_duration(
        self,
        duration_s: float,
        *,
        sample_point_index: int | None = None,
        target_current_a: float = 0.0,
        on_tick: Callable[[], None] | None = None,
        interval_s: float | None = None,
        on_interval: Callable[[float], None] | None = None,
    ) -> bool:
        active_elapsed = 0.0
        next_sample_s = 1.0
        next_interval_s = interval_s
        last_tick = time.monotonic()
        while active_elapsed < max(0.0, duration_s):
            paused_duration = self._await_automatic_resume()
            if paused_duration is None or self._automatic_stop.is_set():
                return False
            last_tick += paused_duration
            remaining = duration_s - active_elapsed
            if self._automatic_stop.wait(min(0.05, remaining)):
                return False
            now = time.monotonic()
            active_elapsed += max(0.0, now - last_tick)
            last_tick = now
            if on_tick is not None:
                on_tick()
            while sample_point_index is not None and next_sample_s <= min(active_elapsed, duration_s) + 0.05:
                self._write_automatic_second_sample(
                    point_index=sample_point_index,
                    elapsed_s=min(next_sample_s, duration_s),
                    target_current_a=target_current_a,
                )
                next_sample_s += 1.0
            while (
                on_interval is not None
                and next_interval_s is not None
                and next_interval_s > 0.0
                and next_interval_s <= min(active_elapsed, duration_s) + 0.05
            ):
                on_interval(min(next_interval_s, duration_s))
                next_interval_s += interval_s or 0.0
        return True

    def _save_record_store(self) -> Path | None:
        records = tuple(self.record_store.snapshot())
        session = self.record_store.current_session
        path = self.record_store.workbook_path
        if not records or session is None or path is None:
            return None
        recorder = self.automatic_sample_recorder
        if recorder is not None:
            recorder.flush_now()
        attempts = self.record_store.list_attempts(session.session_id)
        worker = getattr(self.backend, "export_worker", None)
        if worker is None:
            saved_path = save_test_records(
                path,
                records,
                session=session,
                attempts=attempts,
                automatic_samples_path=(
                    Path(self.automatic_sample_path) if self.automatic_sample_path else None
                ),
            )
        else:
            completed = threading.Event()
            result: dict[str, Any] = {}

            def on_export_done(out_path: str | None, error: Exception | None) -> None:
                result["path"] = out_path
                result["error"] = error
                completed.set()

            submitted = worker.submit(
                ExportTask(
                    target_path=path,
                    records=list(records),
                    callback=on_export_done,
                    session=session,
                    attempts=attempts,
                    automatic_samples_path=(
                        Path(self.automatic_sample_path) if self.automatic_sample_path else None
                    ),
                )
            )
            if not submitted:
                raise RuntimeError("Excel 保存队列已满，请稍后重试")
            safety_started = False
            while not completed.wait(0.05):
                if self._automatic_stop.is_set() and not safety_started:
                    safety_started = True
                    self._start_emergency_ramp_down(
                        self.automatic_terminal_reason or "保存期间收到停止请求"
                    )
            error = result.get("error")
            if error is not None:
                raise error
            out_path = result.get("path")
            if not out_path:
                raise RuntimeError("Excel 保存未返回目标路径")
            saved_path = Path(str(out_path))
        self.record_store.mark_saved(records)
        self.export_path = str(saved_path)
        return saved_path

    def _queue_automatic_export(self) -> None:
        store = self.record_store
        records = tuple(store.snapshot())
        session = store.current_session
        path = store.workbook_path
        if session is not None and session.mode == "automatic" and session.settings.get("selectedScriptId") == TIMED_AGING_SCRIPT_ID:
            self.export_status = "exporting"
            self.export_error = ""
            try:
                archive = self.aging_archive
                if not archive:
                    if self.aging_power_points.total:
                        raise RuntimeError("未创建老化记录文件")
                    # Allow an interrupted startup to export its conditions after a directory change.
                    archive = AgingArchive.begin(self._journal_root, session, path.with_suffix(".aging.csv"))
                    self.aging_archive = archive
                durable = self.aging_recorder.durable_count if self.aging_recorder else 0
                archive.finish(session, self.aging_power_points, durable)
                schedule = aging_record_times_s(session.settings)

                def verified_rows():
                    yield from archive.points(schedule)
                    if archive.count != self.aging_power_points.total:
                        raise ValueError("老化记录文件条数不符，原文件保留")

                save_aging_records(session, verified_rows())
                archive.complete()
            except Exception as exc:
                self.export_status = "failed"
                self.export_error = str(exc)
                self.notify("error", "老化记录导出失败", str(exc))
            else:
                self.export_status = "completed"
                self.export_path = str(session.workbook_path)
                self.notify("info", "老化记录导出完成", self.export_path)
            return
        if not records or session is None or path is None:
            self.export_status = "idle"
            return
        recorder = self.automatic_sample_recorder
        if recorder is not None:
            recorder.flush_now()
        attempts = store.list_attempts(session.session_id)
        sample_path = Path(self.automatic_sample_path) if self.automatic_sample_path else None
        self._export_generation += 1
        generation = self._export_generation
        self.export_status = "exporting"
        self.export_error = ""

        def on_export_done(out_path: str | None, error: Exception | None) -> None:
            final_error = error
            saved_path = None if not out_path else Path(out_path)
            if final_error is None and saved_path is not None:
                try:
                    store.mark_saved(records)
                except Exception as exc:
                    final_error = exc
            if final_error is None and saved_path is not None and sample_path is not None:
                expected = automatic_sample_path(saved_path)
                if sample_path.resolve(strict=False) == expected.resolve(strict=False):
                    try:
                        sample_path.unlink(missing_ok=True)
                    except OSError as exc:
                        self.notify("error", "逐秒记录", f"临时 CSV 删除失败：{exc}")
            if generation != self._export_generation:
                if final_error is not None:
                    self.notify(
                        "error",
                        "上一台 Excel 生成失败",
                        f"SN {session.sn} 的 JSONL 已保留：{final_error}",
                    )
                return
            if final_error is not None:
                self.export_status = "failed"
                self.export_error = str(final_error)
                self.notify(
                    "error",
                    "Excel 生成失败",
                    f"原始测试记录已保存在本地 JSONL：{final_error}",
                )
                return
            if saved_path is None:
                self.export_status = "failed"
                self.export_error = "Excel 生成未返回目标路径"
                return
            self.export_status = "completed"
            self.export_path = str(saved_path)
            if self.automatic_sample_path == str(sample_path or ""):
                self.automatic_sample_path = ""
            self.notify("info", "导出完成", f"测试记录已保存：{saved_path}")

        worker = getattr(self.backend, "export_worker", None)
        if worker is None:
            try:
                saved_path = save_test_records(
                    path,
                    records,
                    session=session,
                    attempts=attempts,
                    automatic_samples_path=sample_path,
                )
            except Exception as exc:
                on_export_done(None, exc)
            else:
                on_export_done(str(saved_path), None)
            return
        submitted = worker.submit(
            ExportTask(
                target_path=path,
                records=list(records),
                callback=on_export_done,
                session=session,
                attempts=attempts,
                automatic_samples_path=sample_path,
            )
        )
        if not submitted:
            on_export_done(None, RuntimeError("Excel 保存队列已满，请稍后重新生成"))

    def _serial_aging_selected(self) -> bool:
        return (self.configuration.get("selectedScriptId") == TIMED_AGING_SCRIPT_ID
                and self.power_supply_kind in SERIAL_SUPPLY_KINDS)

    def _uses_ophir_1500w(self) -> bool:
        reader = self.power_meter_reader
        return (
            self.configuration.get("powerMeterDriverKind") == "ophir"
            and reader is not None and reader.is_ready
            and getattr(reader, "ophir_1500w", False) is True
        )

    def _automatic_hold_required_s(self, index: int, point_count: int) -> float:
        return automatic_voltage_read_delay_s(
            self.power_supply_kind, index, point_count, ophir_1500w=self._uses_ophir_1500w(),
        )

    def _automatic_settings(self) -> AutomaticTestSettings:
        points = tuple(
            AutomaticCurrentPoint(float(item["currentA"]), float(item["dwellS"]))
            for item in self.configuration["customCurrentPoints"]
        )
        timed_aging = self.configuration["selectedScriptId"] == TIMED_AGING_SCRIPT_ID
        serial = self.power_supply_kind in SERIAL_SUPPLY_KINDS
        serial_aging = serial and timed_aging
        target = float(self.configuration["targetCurrentA"])
        settings = AutomaticTestSettings(
            aging_record_times_s=aging_record_times_s(self.configuration) if timed_aging else (),
            initial_current_a=min(SERIAL_RAMP_STEP_A, target) if serial_aging else float(self.configuration["initialCurrentA"]),
            target_current_a=target,
            current_step_a=SERIAL_RAMP_STEP_A if serial_aging else float(self.configuration["currentStepA"]),
            point_timeout_s=float(self.configuration["pointTimeoutS"]),
            ramp_down_step_a=SERIAL_RAMP_STEP_A if serial else float(self.configuration["rampDownStepA"]),
            ramp_down_interval_s=SERIAL_RAMP_INTERVAL_S if serial else float(self.configuration["rampDownIntervalS"]),
            pause_ramp_down_timeout_s=float(self.configuration["pauseRampDownTimeoutS"]),
            use_spectrometer=(
                bool(self.spectrometer_reader and self.spectrometer_reader.is_ready)
                and not self._aging_test_selected()
            ),
            maximum_current_a=self._maximum_current_a(),
            current_plan_mode=str(self.configuration["currentPlanMode"]),
            custom_current_points=points,
            custom_hold_ramp_enabled=(
                str(self.configuration["currentPlanMode"]).lower() == "custom"
                and self.power_supply_kind in SERIAL_SUPPLY_KINDS
            ),
        )
        if self.power_supply_kind in {"az", "cotek"}:
            validate_plan_current = (AzPowerSupply.validate_plan_current if self.power_supply_kind == "az"
                                     else CotekPowerSupply.validate_current)
            # Validate the original values before the shared planner rounds to centiamps.
            for value in (settings.initial_current_a, settings.target_current_a,
                          settings.current_step_a, settings.ramp_down_step_a):
                validate_plan_current(value)
            if settings.current_plan_mode == "custom":
                for point in points:
                    validate_plan_current(point.current_a)
        # A single-point plan uses the final point's (longest) hold.
        max_hold_s = self._automatic_hold_required_s(0, 1)
        observation_s = ENTRY_S + power_confirmation_s(self._uses_ophir_1500w())
        validated = validate_automatic_test_settings(
            settings,
            stable_window_s=automatic_stability_window_s(
                self.configuration.get("selectedScriptId", "standard"), self.configuration["stableWindowS"],
            ),
            power_observation_s=0 if self._aging_test_selected() else observation_s,
            post_stable_delay_s=max_hold_s,
            minimum_ramp_down_interval_s=(
                0.0 if self.power_supply_kind in SERIAL_SUPPLY_KINDS else MIN_POWER_SUPPLY_COMMAND_INTERVAL_S
            ),
            auto_integration=bool(self.configuration["autoIntegration"]),
        )
        if not self._aging_test_selected():
            if validated.point_timeout_s <= observation_s + max_hold_s:
                raise ValueError("单点超时必须为判稳后的读压复核留出时间")
            max_interval_ms = 200 if self.configuration["powerMeterDriverKind"] == "ophir" else 400
            if float(self.configuration["powerMeterIntervalMs"]) > max_interval_ms:
                raise ValueError(f"功率计采集间隔不能超过 {max_interval_ms} ms")
        if self.power_supply_kind in {"ru", "xfr", "cotek", "az"} and self.power_supply_controller is not None:
            currents = build_test_currents(validated)
            previous = 0.0
            for current in currents:
                steps = (current,) if timed_aging else build_custom_hold_ramp_currents(previous, current)
                for step in steps:
                    self.power_supply_controller.validate_current(step)
                previous = current
            for current in build_ramp_down_currents(max(currents, default=0.0), validated.ramp_down_step_a,
                                                   maximum_current_a=validated.maximum_current_a):
                self.power_supply_controller.validate_current(current)
        return validated

    def _pib_error(self, frame: SpectrumFrame) -> str:
        return pib_band_error(
            frame.wavelength, self.configuration["pibCenterWavelengthNm"],
            self.configuration["pibHalfRangeNm"],
        )

    def automatic_readiness(self) -> dict[str, Any]:
        blockers: list[dict[str, str]] = []

        def block(code: str, message: str) -> None:
            blockers.append({"code": code, "message": message})

        if self.automatic.state not in {
            AutomaticTestState.IDLE,
            AutomaticTestState.COMPLETED,
        }:
            block("automatic_not_idle", "当前自动测试尚未重置")
        if not str(self.configuration.get("sn", "")).strip():
            block("missing_sn", "请填写产品 SN")
        if not str(self.configuration.get("outputDir", "")).strip():
            block("missing_output_dir", "请选择测试数据输出目录")

        script_id = str(self.configuration.get("selectedScriptId", "")).strip()
        script = next(
            (item for item in BUILTIN_TEST_SCRIPTS if str(item.get("id")) == script_id),
            None,
        )
        if script is None:
            block("invalid_script", "请选择有效的测试脚本")
        elif self.power_supply_kind not in tuple(
            script.get("powerSupplyKinds", ()) or (self.power_supply_kind,)
        ):
            block("script_power_supply_mismatch", "当前测试脚本与电源类型不兼容")

        supply = self._power_supply()
        if self.power_supply_kind in VERIFIED_SHUTDOWN_SUPPLY_KINDS and self.shutdown_requested and not self.shutdown_confirmed:
            block("shutdown_unconfirmed", "电源安全下电尚未确认，请先执行归零下电并确认成功")
        if supply is None:
            block("power_supply_not_connected", "请先连接电源控制器")
        if self.power_supply_identity_error:
            block("power_supply_identity_error", f"电源状态异常：{self.power_supply_identity_error}")
        if self.power_supply_kind != "ch341" and float(self.active_current_a or 0.0) > 0.005:
            block("output_current_not_zero", "开始自动测试前必须先将输出电流归零")
        if supply is not None and self.power_supply_kind in SERIAL_SUPPLY_KINDS and not supply.output_enabled:
            block(f"{self.power_supply_kind}_output_disabled", "请先开启电源输出")
        if supply is not None and self.power_supply_kind in {"cotek", "az"}:
            try:
                self.power_supply_controller.require_voltage(self.configuration[f"{self.power_supply_kind}VoltageV"])
            except ValueError as exc:
                block(f"{self.power_supply_kind}_voltage_unconfirmed", str(exc))

        if self.spectrometer_reader is not None and not self._aging_test_selected():
            frame = self.latest_spectrum
            if not self.spectrometer_reader.is_ready or frame is None:
                block("spectrum_pending", "请等待光谱仪返回首帧数据，再开始测试")
            elif error := self._pib_error(frame):
                block("invalid_pib_band", error)

        if not str(self.configuration.get("powerMeterResource", "")).strip():
            block("power_meter_not_selected", "请选择功率计资源")
        try:
            if self.configuration.get("powerMeterResource"):
                self.backend.aliases.check("powerMeter", self.configuration, verify_port=False)
            self.backend.power_meter_profiles.require_ready()
            self._automatic_settings()
        except (TypeError, ValueError) as exc:
            block("invalid_test_settings", str(exc))

        return {"ready": not blockers, "blockers": blockers}

    def _require_automatic_ready(self) -> AutomaticTestSettings:
        readiness = self.automatic_readiness()
        blockers = readiness["blockers"]
        if blockers:
            raise ValueError("；".join(str(item["message"]) for item in blockers))
        return self._automatic_settings()

    def _aging_test_selected(self) -> bool:
        return self.configuration.get("selectedScriptId") in (AGING_TEST_SCRIPT_ID, TIMED_AGING_SCRIPT_ID)

    def _aging_label(self) -> str:
        return "老化模式" if self.configuration.get("selectedScriptId") == TIMED_AGING_SCRIPT_ID else "AU 老化测试"

    def start_automatic(self, params: dict[str, Any]) -> None:
        with self.command_safety.command():
            self._start_automatic_impl(params)

    def _shutdown_on_aging_start_failure(self, settings: AutomaticTestSettings) -> None:
        # A serial supply is already enabled when the operator starts the run.
        if settings.aging_record_times_s:
            try:
                self.safe_ramp_down()
            except Exception as exc:
                self.notify("error", "老化启动失败，电源下电未确认", str(exc))

    def _start_automatic_impl(self, params: dict[str, Any]) -> None:
        if self._automatic_thread is not None and self._automatic_thread.is_alive():
            raise ValueError("自动测试已在运行")
        self._require_output_safety()
        self.configure(params)
        if self.automatic.state == AutomaticTestState.COMPLETED:
            self._reset_completed_automatic(clear_sn=False, require_shutdown=False)
        aging_test = self._aging_test_selected()
        if not aging_test:
            self._select_latest_test_reference(params)
        settings = self._require_automatic_ready()
        # CH341 can enable output before the reader reports ready. Resolve
        # lazy dependencies before starting the session or any device worker.
        if not aging_test and settings.use_spectrometer:
            try:
                prepare_spectrum_analysis()
            except Exception as exc:
                raise RuntimeError(f"光谱分析初始化失败：{exc}") from exc
            self.command_safety.check()
        self.reset_charts()
        self.automatic.start(
            settings,
            power_meter_ready=bool(self.power_meter_reader and self.power_meter_reader.is_ready),
            spectrum_meter_ready=bool(self.spectrometer_reader and self.spectrometer_reader.is_ready),
        )
        self.automatic_hold_started_at = None
        self.automatic_started_at = time.monotonic()
        self.automatic_finished_at = None
        self.automatic_run_context = {
            key: str(self.configuration.get(key, ""))
            for key in ("sn", "station", "testTemperatureC", "selectedScriptId")
        }
        tec_temperature = self.backend.tec.snapshot()["testTemperatureC"]
        if tec_temperature is not None:
            self.automatic_run_context["testTemperatureC"] = tec_temperature
        self.automatic_terminal_outcome = None
        self.automatic_terminal_reason = ""
        self._clear_shutdown_result()
        self.power_drop_protection.reset()
        self._reset_automatic_wavelength_stability(None)
        self.export_status = "recording"
        self.export_path = ""
        self.export_error = ""
        self._automatic_retry_requested = False
        self._automatic_retry_reason = ""
        self._automatic_pause_holds_current = False
        self._automatic_spectrum_generation = None
        self._automatic_integration_progress = None
        self._clear_automatic_pause()
        self._export_generation += 1
        try:
            if settings.aging_record_times_s:
                # Clear the prior run's signal before starting the meter. An
                # immediate reader failure must survive the worker hand-off.
                with self.command_safety.commit():
                    self._automatic_stop.clear()
            if aging_test:
                self.record_store = self._new_record_store()
            if not aging_test or settings.aging_record_times_s:
                self._begin_recording_session(settings)
        except Exception as exc:
            self._shutdown_on_aging_start_failure(settings)
            self.automatic = AutomaticTestOrchestrator()
            self.record_store = self._new_record_store()
            self.export_status = "failed"
            self.export_error = str(exc)
            self._close_automatic_sample_recorder()
            raise
        started_power_reader = self.power_meter_reader is None
        started_spectrum_reader = (
            not aging_test and settings.use_spectrometer and self.spectrometer_reader is None
        )
        try:
            if self.power_meter_reader is None:
                self.start_power_meter()
            if not aging_test and settings.use_spectrometer:
                if self.spectrometer_reader is None:
                    self.start_spectrometer()
                if self.spectrometer_reader is not None:
                    self.spectrometer_reader.use_fixed_integration_time(
                        int(self.configuration["integrationTimeUs"])
                    )
        except Exception as exc:
            self._shutdown_on_aging_start_failure(settings)
            if started_power_reader:
                self.stop_power_meter()
            else:
                self._restore_manual_power_stability()
            if started_spectrum_reader:
                self.stop_spectrometer()
            self._close_automatic_sample_recorder()
            self.record_store = self._new_record_store()
            self.automatic = AutomaticTestOrchestrator()
            self.export_status = "failed"
            self.export_error = str(exc)
            raise
        # Starting the worker and resetting its stop event are one short
        # transition. An emergency invalidates this request before signaling
        # the stop event, so an old start cannot clear that signal afterwards.
        try:
            with self.command_safety.commit():
                self._automatic_command_generation = self.command_safety.token()
                if not settings.aging_record_times_s:
                    self._automatic_stop.clear()
                self._automatic_resume.set()
                self._automatic_thread = threading.Thread(
                    target=self._run_automatic,
                    name="automatic-test",
                    daemon=True,
                )
                self._automatic_thread.start()
        except Exception:
            self._automatic_stop.set()
            self._shutdown_on_aging_start_failure(settings)
            self._restore_manual_power_stability()
            self.automatic.complete()
            self.automatic_finished_at = time.monotonic()
            self.automatic_detail = "启动已取消，请等待安全停止完成"
            self._close_automatic_sample_recorder()
            raise

    def _restore_manual_power_stability(self) -> None:
        with self._lock:
            self._power_point = None

    def _begin_automatic_measurement_window(
        self,
        current_a: float | None = None,
    ) -> tuple[int, int]:
        """Return boundaries that exclude samples from the previous setpoint."""
        reader = self.power_meter_reader
        if reader is None:
            raise RuntimeError("功率计采集线程未运行")
        with self._lock:
            stability_generation = reader.reset_stability_window()
            self._power_point = None if current_a is None else PowerPoint(
                reader, stability_generation, current_a,
                ophir=self.configuration["powerMeterDriverKind"] == "ophir",
                interval_ms=float(self.configuration["powerMeterIntervalMs"]),
            )
            self.automatic_stability_generation = stability_generation
            self.automatic_stability_reading = None
            self.automatic_stable_hold_elapsed_s = 0.0
            spectrum_revision = self.spectrum_revision
        return stability_generation, spectrum_revision

    def _fresh_automatic_measurement(
        self,
        *,
        stability_generation: int,
        spectrum_revision: int,
        use_spectrometer: bool,
        minimum_received_monotonic_s: float | None = None,
        require_live: bool = False,
        hold_epoch: int | None = None,
    ) -> tuple[PowerMeterReading, Any] | None:
        """Only the hold loop may request a swing, solely to freeze its timer."""
        holding_swing = False
        with self._lock:
            reading = self.latest_power
            frame = self.latest_spectrum
            current_spectrum_revision = self.spectrum_revision
            wavelength_stable = self.latest_wavelength_stable
            automatic_spectrum_generation = self._automatic_spectrum_generation
            auto_integration = bool(self.configuration["autoIntegration"])
            power_received_at = self.latest_power_received_monotonic_s
            spectrum_received_at = self.latest_spectrum_received_monotonic_s
            if require_live:
                now = time.monotonic()
                if self._power_point is not None and not self._power_point.live(
                    reading, self.power_meter_reader, self._automatic_pause_generation, now,
                ):
                    holding_swing = self._power_point.holding_swing(
                        hold_epoch, reading, self.power_meter_reader, self._automatic_pause_generation, now,
                    )
                    if not holding_swing:
                        return None
                power_gap_s = max(1.0, float(self.configuration["powerMeterIntervalMs"]) * 3.0 / 1000.0)
                spectrum_gap_s = max(1.0, float(self.configuration["spectrometerIntervalMs"]) * 3.0 / 1000.0)
                if (
                    self.power_meter_reader is None or not self.power_meter_reader.is_ready
                    or power_received_at is None or not 0 <= now - power_received_at <= power_gap_s
                    or reading is None or not math.isfinite(reading.power_w)
                ):
                    return None
                if use_spectrometer and (
                    self.spectrometer_reader is None or not self.spectrometer_reader.is_ready
                    or spectrum_received_at is None or not 0 <= now - spectrum_received_at <= spectrum_gap_s
                ):
                    return None

        if (
            reading is None
            or reading.stability_generation != stability_generation
            or (not reading.stable and not holding_swing)
        ):
            return None
        if (
            minimum_received_monotonic_s is not None
            and (power_received_at is None or power_received_at < minimum_received_monotonic_s)
        ):
            return None
        if not use_spectrometer:
            return reading, None
        if auto_integration and (
            automatic_spectrum_generation is None
            or frame is None
            or frame.acquisition_generation != automatic_spectrum_generation
            or not frame.integration_ready
        ):
            return None
        if (
            frame is None
            or current_spectrum_revision <= spectrum_revision
        ):
            return None
        if (
            minimum_received_monotonic_s is not None
            and (spectrum_received_at is None or spectrum_received_at < minimum_received_monotonic_s)
        ):
            return None
        if bool(getattr(frame.saturation, "saturated", False)):
            return None
        if not wavelength_stable:
            return None
        return reading, frame

    def _reset_automatic_wavelength_stability(self, current_a: float | None) -> None:
        with self._lock:
            self.wavelength_stability_detector = WavelengthStabilityDetector(
                automatic_stability_window_s(
                    self.configuration.get("selectedScriptId", "standard"),
                    self.configuration["stableWindowS"],
                ),
                automatic_wavelength_stability_tolerance_nm(current_a),
            )
            self.latest_wavelength_stable = False
            self.latest_wavelength_span_nm = math.inf

    def _wait_for_automatic_stability(
        self,
        settings: AutomaticTestSettings,
        current_a: float,
        *,
        retry_reason: str = "",
        budget: _AutomaticPointBudget | None = None,
    ) -> tuple[PowerMeterReading, Any, int, int]:
        """Wait for a fresh joint-stability latch for the active setpoint."""
        self._reset_automatic_wavelength_stability(current_a)
        stability_generation, spectrum_revision = self._begin_automatic_measurement_window(current_a)
        auto_integration = settings.use_spectrometer and bool(self.configuration["autoIntegration"])
        if auto_integration:
            with self._lock:
                self._automatic_spectrum_generation = None
                self._automatic_integration_progress = None
                # Stop continuous/manual auto-exposure and any previous point
                # before waiting for this current's power stability.
                if self.spectrometer_reader is None:
                    raise RuntimeError("光谱仪采集线程未运行")
                self.spectrometer_reader.use_fixed_integration_time(int(self.configuration["integrationTimeUs"]))
        self.automatic.set_state(AutomaticTestState.WAITING_STABLE)
        self.automatic_detail = (
            f"{retry_reason}，正在重新判稳" if retry_reason else f"正在等待 {current_a:g} A 稳定"
        )
        if budget is None:
            budget = _AutomaticPointBudget(time.monotonic() + settings.point_timeout_s)
        while True:
            if self._automatic_stop.is_set():
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            paused_duration = self._await_automatic_resume()
            if paused_duration is None:
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            budget.deadline += paused_duration
            if time.monotonic() > budget.deadline:
                break
            if auto_integration and self._automatic_spectrum_generation is None:
                power_measurement = self._fresh_automatic_measurement(
                    stability_generation=stability_generation,
                    spectrum_revision=spectrum_revision,
                    use_spectrometer=False,
                    require_live=True,
                )
                if power_measurement is not None:
                    with self._lock:
                        if self.spectrometer_reader is None:
                            raise RuntimeError("光谱仪采集线程未运行")
                        self._automatic_spectrum_generation = self.spectrometer_reader.begin_point_auto_integration()
                        spectrum_revision = self.spectrum_revision
                        self.automatic_detail = f"{current_a:g} A 功率稳定，正在自动调整积分至 80%～90%"
            measurement = self._fresh_automatic_measurement(
                stability_generation=stability_generation,
                spectrum_revision=spectrum_revision,
                use_spectrometer=settings.use_spectrometer,
                require_live=True,
            )
            remaining_s = budget.deadline - time.monotonic()
            if measurement is not None and remaining_s >= 0.0:
                reading, frame = measurement
                return reading, frame, stability_generation, spectrum_revision
            if remaining_s <= 0.0:
                break
            time.sleep(min(0.05, remaining_s))
        raise TimeoutError(f"{current_a:g} A 测试点等待稳定超时")

    def _wait_for_automatic_stable_hold(
        self,
        settings: AutomaticTestSettings,
        current_a: float,
        index: int,
        stability_generation: int,
        spectrum_revision: int,
        *,
        budget: _AutomaticPointBudget | None = None,
    ) -> tuple[PowerMeterReading, Any]:
        """Respect explicit dwell and controller-specific confirmation before reading."""
        required_s = self._automatic_hold_required_s(index, len(self.automatic.currents))
        dwell_s = self.automatic.current_dwell_s
        timer = StableHoldTimer(required_s, max(1.0, float(self.configuration["powerMeterIntervalMs"]) * 3.0 / 1000.0))
        hold_epoch = None
        swing_hold = False
        started_at = time.monotonic()
        self.automatic_hold_started_at = started_at
        deadline = (budget.deadline if budget is not None else started_at + settings.point_timeout_s) + dwell_s
        next_sample_s = 1.0
        while True:
            paused_s = self._await_automatic_resume()
            if paused_s is None or self._automatic_stop.is_set():
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            if paused_s > 0.0:
                timer.reset()
                hold_epoch = None
                started_at += paused_s
                deadline += paused_s
                if budget is not None:
                    budget.deadline += paused_s
                self.automatic_hold_started_at = started_at
            with self._lock:
                now = time.monotonic()
                if self._automatic_stop.is_set():
                    raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                if now > deadline:
                    break
                if self.automatic.state == AutomaticTestState.PAUSED:
                    continue
                measurement = self._fresh_automatic_measurement(
                    stability_generation=stability_generation,
                    spectrum_revision=spectrum_revision,
                    use_spectrometer=settings.use_spectrometer,
                    require_live=True,
                    hold_epoch=hold_epoch if swing_hold and timer.elapsed_s > 0 else None,
                )
                if measurement is None:
                    timer.reset()
                    hold_epoch = None
                    self.automatic_stable_hold_elapsed_s = 0.0
                    self.automatic.set_state(AutomaticTestState.WAITING_STABLE)
                    self.automatic_detail = (
                        f"{current_a:g} A 稳定中断，重新判稳后保持 {required_s:g} 秒"
                        if required_s else f"{current_a:g} A 稳定中断，重新等待稳定"
                    )
                elif not measurement[0].stable:
                    # A live Ophir 1500 W swing with all other inputs valid.
                    # Never credit the pause, read voltage or save from here.
                    timer.freeze()
                    self.automatic_stability_reading = measurement[0]
                    self.automatic.set_state(AutomaticTestState.WAITING_VOLTAGE)
                    self.automatic_detail = f"{current_a:g} A 功率波动，暂停计时，已保持 {timer.elapsed_s:.1f} 秒"
                else:
                    reading, frame = measurement
                    swing_hold = required_s > 0 and reading.ophir_1500w is True
                    if reading.ophir_1500w and reading.plateau_epoch != hold_epoch:
                        if swing_hold and self._power_point and self._power_point.only_swings_since(hold_epoch):
                            timer.freeze()
                        else:
                            timer.reset()
                        hold_epoch = reading.plateau_epoch
                    elapsed_s = timer.observe(reading.elapsed_s, self.latest_power_received_monotonic_s, now, stable=True)
                    self.automatic_stable_hold_elapsed_s = elapsed_s
                    self.automatic_stability_reading = reading
                    self.automatic.set_state(AutomaticTestState.WAITING_VOLTAGE)
                    if required_s:
                        self.automatic_detail = f"{current_a:g} A 已稳定，保持 {elapsed_s:.1f} / {required_s:g} 秒"
                    elif now - started_at < dwell_s:
                        self.automatic_detail = f"{current_a:g} A 已稳定，停留 {now - started_at:.1f} / {dwell_s:g} 秒"
                    else:
                        self.automatic_detail = f"{current_a:g} A 已稳定，正在读取输出电压"
                    power_w = self._stable_power_w(reading)
                    if self._power_point is None and self.stable_power_points.get(current_a) != power_w:
                        self.stable_power_points[current_a] = power_w
                        self.efficiency_points.pop(current_a, None)
                        self.series_revisions["stable"] += 1
                    if elapsed_s >= required_s and now - started_at >= dwell_s:
                        return reading, frame
            if now >= deadline:
                break
            while self.automatic_sample_recorder is not None and dwell_s > 0 and next_sample_s <= min(dwell_s, now - started_at):
                self._write_automatic_second_sample(point_index=index + 1, elapsed_s=next_sample_s, target_current_a=current_a)
                next_sample_s += 1.0
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0.0:
                break
            if self._automatic_stop.wait(min(0.05, remaining_s)):
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
        if swing_hold:
            raise TimeoutError(f"{current_a:g} A 测试点超时，未能累计稳定 {required_s:g} 秒")
        raise TimeoutError(
            f"{current_a:g} A 测试点未能连续保持稳定 {required_s:g} 秒"
            if required_s else f"{current_a:g} A 测试点等待稳定超时"
        )

    @staticmethod
    def _stable_power_w(reading: PowerMeterReading) -> float:
        """Use the stability-window median for LIV points, matching main."""
        median_w = float(reading.stable_median_w)
        return median_w if math.isfinite(median_w) else float(reading.power_w)

    def _wait_for_automatic_acquisition(self, timeout_s: float = 15.0) -> None:
        deadline = time.monotonic() + timeout_s
        while not self.automatic.acquisition_ready:
            if self._automatic_stop.wait(0.05):
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            self._await_automatic_resume()
            if time.monotonic() >= deadline:
                raise TimeoutError("采集设备在 15 秒内未全部就绪")

    def _wait_for_aging_power_meter(self, timeout_s: float = 15.0) -> None:
        deadline = time.monotonic() + timeout_s
        while not self.automatic.power_meter_ready:
            if self._automatic_stop.wait(0.05):
                raise RuntimeError(self.automatic_terminal_reason or f"{self._aging_label()}已停止")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"功率计在 {timeout_s:g} 秒内未就绪，无法开始{self._aging_label()}")

    def _record_aging_power_sample(
        self, elapsed_s: float, *, hold_start: float | None = None,
    ) -> None:
        with self._lock:
            reader = self.power_meter_reader
            reading, received_at = self.latest_power, self.latest_power_received_monotonic_s
            freshness_limit_s = max(
                5.0,
                float(self.configuration["powerMeterIntervalMs"]) / 1_000.0 * 3.0,
            )
            if (
                reader is None
                or not reader.is_ready
                or reading is None
                or received_at is None
                or time.monotonic() - received_at > freshness_limit_s
                or not math.isfinite(float(reading.power_w))
            ):
                raise RuntimeError(f"{self._aging_label()}功率采样失败：功率计没有新鲜有效读数")
            elapsed_minutes = elapsed_s / 60.0
            power_w = float(reading.power_w)
            point = {"elapsedMinutes": elapsed_minutes, "powerW": power_w}
            if hold_start is not None:
                point["receivedS"] = received_at - hold_start
            self.aging_power_points.append(point)
            self.series_revisions["aging"] += 1
            if hold_start is not None and self.automatic_sample_recorder is not None:
                self.automatic_sample_recorder.write_aging(elapsed_minutes, power_w)
        self.automatic_detail = (
            f"{self.automatic.current_a or 0:g} A 老化中：已记录 {elapsed_minutes:g} 分钟功率 {power_w:.6g} W"
        )

    def _set_automatic_current(self, current_a: float) -> None:
        generation = getattr(self, "_automatic_command_generation", self.command_safety.token())
        with self.command_safety.command(generation):
            if self._automatic_stop.is_set():
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            self._set_automatic_current_impl(current_a)

    def _set_automatic_current_impl(self, current_a: float) -> None:
        try:
            self.set_current({"currentA": current_a}, wait_for_slot=True)
        except AgingWriteUncertain as exc:
            self.aging_communication_fault = "通信异常，暂停升流并核查电流"
            measured = self._verify_aging_current_once(current_a, exc)
            with self._lock:
                self.command_safety.check()
                if self._automatic_stop.is_set():
                    raise RuntimeError("自动测试已停止")
                self.active_current_a = current_a
                self.configuration["setCurrentA"] = current_a
                self.latest_power_supply_output_current_a = measured
                self.aging_communication_fault = ""
                self.notify("warning", "老化通信恢复", f"写入未确认，回读 {measured:g} A 符合目标")
        except PowerAdvanceBlocked:
            raise
        except Exception:
            if (self.automatic.settings and self.automatic.settings.aging_record_times_s):
                raise
            if self.power_supply_kind != "ch341" or self._automatic_stop.is_set():
                raise
            # main retries one legacy CH341 write after the mandatory command
            # interval; transient I2C failures must not lose the whole point.
            if not self._wait_automatic_duration(MIN_POWER_SUPPLY_COMMAND_INTERVAL_S):
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            self.set_current({"currentA": current_a}, wait_for_slot=True)

    def _validate_automatic_spectrum(self, frame: SpectrumFrame | None) -> None:
        if frame is None:
            return
        peak = float(frame.peak_intensity)
        if not math.isfinite(peak):
            raise AutomaticPointQualityError(
                AttemptValidity.WEAK_SIGNAL,
                f"光谱峰值无效：{peak} counts",
            )
        if bool(frame.saturation and frame.saturation.saturated):
            raise AutomaticPointQualityError(
                AttemptValidity.SATURATED,
                f"光谱饱和（峰值 {frame.saturation.peak_intensity:.0f} counts）；"
                "请缩短积分时间或调整光路后重试当前测试点",
                hold_current=True,
            )

        if error := self._pib_error(frame):
            raise AutomaticPointQualityError(AttemptValidity.DEVICE_ERROR, error)

    def _read_stable_point_voltage(
        self, settings: AutomaticTestSettings, current_a: float, index: int,
        generation: int, spectrum_revision: int, budget: _AutomaticPointBudget,
    ) -> tuple[PowerMeterReading, SpectrumFrame | None, float]:
        """Bracket the voltage read with fresh frames on the same plateau."""
        while True:
            reading, frame = self._wait_for_automatic_stable_hold(
                settings, current_a, index, generation, spectrum_revision, budget=budget,
            )
            self._validate_automatic_spectrum(frame)
            with self._supply_io_lock:
                self._tdk_voltage_burst_stop.set()
                self._reserve_power_supply_command(wait=True)
                voltage = self._require_power_supply().read_output_voltage()
                self.latest_power_supply_output_voltage_v = float(voltage)
            if self._power_point is None:
                return reading, frame, voltage
            finished = time.monotonic()
            deadline = budget.deadline + self.automatic.current_dwell_s
            while time.monotonic() <= deadline:
                if self._automatic_stop.is_set():
                    raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                measurement = self._fresh_automatic_measurement(
                    stability_generation=generation, spectrum_revision=spectrum_revision,
                    use_spectrometer=settings.use_spectrometer, require_live=True,
                )
                if (measurement is None or self.automatic.state == AutomaticTestState.PAUSED
                        or measurement[0].plateau_epoch != reading.plateau_epoch):
                    # Discard this voltage. The same point and timeout budget
                    # must qualify again before another voltage read.
                    with self._lock:
                        self.automatic_stable_hold_elapsed_s = 0.
                        if self._power_point is not None:
                            self._power_point.invalidate()
                    break
                latest, latest_frame = measurement
                if (latest.elapsed_s > reading.elapsed_s
                        and latest.transaction_started_monotonic_s >= finished):
                    self._validate_automatic_spectrum(latest_frame)
                    return latest, latest_frame, voltage
                self._automatic_stop.wait(.01)
            else:
                raise TimeoutError(f"{current_a:g} A 读压后未获得新的稳定读数")

    def _run_automatic_point(
        self,
        index: int,
        current_a: float,
        settings: AutomaticTestSettings,
    ) -> None:
        self._wait_for_automatic_acquisition()
        with self._lock:
            if self._automatic_stop.is_set():
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            self.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
        self._automatic_integration_progress = None
        self.automatic_detail = f"正在设置 {current_a:g} A"
        # The orchestrator indexes measurement points only. The ramp has no
        # stability window, dwell, spectral adjustment or record of its own.
        if self.power_supply_kind in SERIAL_SUPPLY_KINDS:
            ramp_currents = build_custom_hold_ramp_currents(
                max(0.0, float(self.active_current_a or 0.0)),
                current_a,
            )
            for ramp_index, ramp_current_a in enumerate(ramp_currents):
                self.automatic_detail = f"正在设置 {ramp_current_a:g} A，测试点 {current_a:g} A"
                self._set_automatic_current(ramp_current_a)
                if ramp_index < len(ramp_currents) - 1 and not self._wait_automatic_duration(SERIAL_RAMP_INTERVAL_S):
                    raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
        else:
            self._set_automatic_current(current_a)

        budget = _AutomaticPointBudget(time.monotonic() + settings.point_timeout_s)
        (
            stable_reading,
            stable_frame,
            stability_generation,
            spectrum_revision,
        ) = self._wait_for_automatic_stability(settings, current_a, budget=budget)

        dwell_s = self.automatic.current_dwell_s
        stable_reading, stable_frame, raw_voltage_v = self._read_stable_point_voltage(
            settings, current_a, index, stability_generation, spectrum_revision, budget,
        )
        stable_power_w = self._stable_power_w(stable_reading)
        voltage_v = (
            compensate_tdk_output_voltage(raw_voltage_v, current_a)
            if self.power_supply_kind == "tdk"
            else raw_voltage_v
        )
        efficiency = (
            stable_power_w / current_a / voltage_v * 100.0
            if current_a > 0.0 and voltage_v > 0.0
            else math.nan
        )
        if self.automatic_sample_recorder is not None:
            self._write_automatic_second_sample(
                point_index=index + 1,
                elapsed_s=max(dwell_s, time.monotonic() - (self.automatic_hold_started_at or time.monotonic())),
                target_current_a=current_a,
            )
        frame = stable_frame
        stats = None if frame is None else frame.stats
        record = ExcelTestRecord(
            current_a=current_a,
            voltage_v=voltage_v,
            power_w=stable_power_w,
            efficiency=efficiency / 100.0,
            peak_wavelength_nm=math.nan if stats is None else stats.peak_wavelength_nm,
            centroid_nm=math.nan if stats is None else stats.centroid_nm,
            fwhm_nm=math.nan if stats is None else stats.fwhm_nm,
            pib=(
                math.nan
                if frame is None
                else calculate_pib(
                    frame.wavelength,
                    frame.intensity,
                    center_nm=float(self.configuration.get("pibCenterWavelengthNm", 976.0)),
                    half_range_nm=float(self.configuration.get("pibHalfRangeNm", 1.5)),
                )
            ),
            wavelength=[] if frame is None else list(frame.wavelength),
            intensity=[] if frame is None else list(frame.intensity),
            smsr_db=math.nan if frame is None or frame.smsr is None else frame.smsr.smsr_db,
            test_station=str(self.configuration["station"]),
        )
        with self._lock:
            if self._automatic_stop.is_set():
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            self.automatic.set_state(AutomaticTestState.SAVING_POINT)
            self.automatic_stability_reading = stable_reading
        while True:
            if self._automatic_stop.is_set():
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
            with self._lock:
                point = self._power_point
                if point is not None and not point.live(
                    self.latest_power, self.power_meter_reader, self._automatic_pause_generation,
                    time.monotonic(), stable_reading.plateau_epoch,
                ):
                    raise RuntimeError("记录前功率失稳或采样中断，请重试当前点")
                diagnostic = {"algorithm": ALGORITHM}
            try:
                self.record_store.queue(
                    record,
                    actual_current_a=float(self.active_current_a or current_a),
                    voltage_raw_v=raw_voltage_v,
                    stable_window_s=stable_reading.stable_window_s,
                    power_stability=diagnostic,
                    integration_time_us=(
                        int(frame.integration_time_us)
                        if frame is not None and getattr(frame, "integration_time_us", None) is not None
                        else int(self.configuration["integrationTimeUs"])
                    ),
                )
                break
            except SessionJournalError as exc:
                self._set_automatic_pause(
                    str(exc),
                    kind="record_persistence_failed",
                    hold_current=False,
                    retry_point=False,
                )
                self.notify(
                    "error",
                    "本地记录失败",
                    f"{exc}；测试不会进入下一点",
                )
                if self._await_automatic_resume() is None:
                    raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                self.automatic.set_state(AutomaticTestState.SAVING_POINT)
        with self._lock:
            if point is not None:
                point.recorded_epoch = stable_reading.plateau_epoch
                if point.ophir and stable_reading.ophir_1500w:
                    point.reconfirm_deadline = budget.deadline + dwell_s
            self.stable_power_points[current_a] = stable_power_w
            self.efficiency_points[current_a] = efficiency
            self.series_revisions["stable"] += 1
        self.export_status = "recording"
        self.automatic_detail = f"{current_a:g} A 已写入本地测试记录"
        if self.automatic.state == AutomaticTestState.PAUSED:
            self._automatic_retry_requested = False
            if self._await_automatic_resume() is None:
                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")

    def _verify_aging_current_once(self, target, original):
        # Never repeat an ambiguous write. Stop invalidates even a successful late read.
        with self._supply_io_lock:
            self._reserve_power_supply_command(wait=True)
            self.command_safety.check()
            if self._automatic_stop.is_set():
                raise RuntimeError("自动测试已停止")
            try:
                actual = float(self._require_power_supply().read_output_current())
            except Exception as exc:
                raise RuntimeError(f"老化通信异常：{original}，复读失败：{exc}") from exc
            if not math.isfinite(actual) or actual <= 0 or abs(actual - target) > 0.1 + 1e-9:
                raise RuntimeError(f"老化通信异常：{original}，复读 {actual:g} A 不符合目标 {target:g} A")
            return actual

    def _wait_for_aging_current(self, target: float, timeout: float) -> None:
        self.automatic_detail = f"等待实际电流达到 {target:g} A（±0.1 A）"
        deadline = time.monotonic() + timeout
        while not self._automatic_stop.is_set():
            with self._supply_io_lock:
                self._reserve_power_supply_command(wait=True)
                if self._automatic_stop.is_set():
                    break
                try:
                    measured = float(self._require_power_supply().read_output_current())
                except Exception as exc:
                    if self.power_supply_kind != "ch341":
                        raise
                    self.aging_communication_fault = "通信异常，核查电流"
                    measured = self._verify_aging_current_once(target, exc)
                    self.aging_communication_fault = ""
                self.latest_power_supply_output_current_a = measured if math.isfinite(measured) else None
                self._last_live_current_read_at = time.monotonic()
            if not math.isfinite(measured):
                raise RuntimeError("老化电流回读无效")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"老化电流未达到 {target:g} A，实际 {measured:g} A")
            if measured > 0 and abs(measured - target) <= 0.1 + 1e-9:
                return
            if measured > target + 0.1:
                raise RuntimeError(f"老化电流超过目标值，实际 {measured:g} A")
            self._automatic_stop.wait(min(0.2, max(0., deadline - time.monotonic())))
        raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")

    def _read_aging_supply(self, next_deadline: float, shutdown_deadline: float) -> None:
        """Read a pair outside the station state lock, reserving a CH341 stop slot."""
        gap = MIN_POWER_SUPPLY_COMMAND_INTERVAL_S if self.power_supply_kind == "ch341" else 0.
        supply = self._require_power_supply()
        values = []
        for read in (supply.read_output_current, supply.read_output_voltage):
            with self._supply_io_lock:
                if self._automatic_stop.is_set() or self.aging_monitor_stop.is_set():
                    return
                # CH341 must leave a command slot for ramp-down. Never queue
                # telemetry across another point or a shutdown deadline.
                earliest = time.monotonic() + self._power_supply_command_delay()
                last_read = earliest + (0 if values else gap)
                if last_read >= next_deadline or last_read + gap >= shutdown_deadline:
                    return
                self._reserve_power_supply_command(wait=True)
                if self._automatic_stop.is_set() or self.aging_monitor_stop.is_set():
                    return
                try:
                    value = float(read())
                    if not math.isfinite(value):
                        raise ValueError("电源读回无效")
                except Exception as exc:
                    self.latest_power_supply_output_current_a = None
                    self.latest_power_supply_output_voltage_v = None
                    if (self.power_supply_kind == "ch341" and not values and self.automatic.settings
                            and time.monotonic() + self._power_supply_command_delay() + gap < shutdown_deadline
                            and not self.aging_monitor_stop.is_set()):
                        self.aging_communication_fault = "通信异常，核查电流"
                        value = self._verify_aging_current_once(self.automatic.settings.target_current_a, exc)
                        self.aging_communication_fault = ""
                    else:
                        raise RuntimeError(f"老化电源读回失败：{exc}") from exc
                values.append(value)
        with self._lock:
            if not self._automatic_stop.is_set() and not self.aging_monitor_stop.is_set():
                self.latest_power_supply_output_current_a, self.latest_power_supply_output_voltage_v = values
                self.aging_feedback_at = time.monotonic()

    def _start_aging_monitor(self, end):
        # Coalesce requests. No device transaction runs on the recording clock.
        wake = threading.Event()
        stop = self.aging_monitor_stop = threading.Event()

        def monitor():
            while not stop.is_set():
                wake.wait(5.0)
                wake.clear()
                if stop.is_set() or self._automatic_stop.is_set() or time.monotonic() >= end:
                    return
                try:
                    self._read_aging_supply(end, end)
                except Exception as exc:
                    if not stop.is_set() and not self._automatic_stop.is_set():
                        self.aging_communication_fault = str(exc)
                        self.automatic_terminal_reason = str(exc)
                        self._automatic_stop.set()
                        self._automatic_resume.set()
                    return

        worker = threading.Thread(target=monitor, name="aging-supply-monitor", daemon=True)
        worker.start()
        return wake

    def _run_timed_aging_hold(self, times_s: AgingSchedule | tuple[float, ...]) -> None:
        settings = self.automatic.settings
        target = settings.target_current_a
        self._wait_for_aging_current(target, settings.point_timeout_s)
        confirmed_at = time.monotonic()
        settle_s = times_s.settle_ms / 1000 if isinstance(times_s, AgingSchedule) else 0.
        start = confirmed_at + settle_s
        unit = (self.configuration.get("agingSchedule") or {}).get("durationUnit", "min")
        divisor, label = {"min": (60, "分钟"), "h": (3600, "小时"), "d": (86400, "天")}[unit]
        freshness_s = max(5.0, self.configuration["powerMeterIntervalMs"] * 0.003)
        self.aging_feedback_at = confirmed_at
        wake = self._start_aging_monitor(start + times_s[-1])
        try:
            self._record_timed_aging(times_s, start, confirmed_at, freshness_s, divisor, label, wake)
        finally:
            self.aging_monitor_stop.set()
            wake.set()

    def _record_timed_aging(self, times_s, start, confirmed_at, freshness_s, divisor, label, wake):
        # Use the same interruptible wait and device watchdogs before and after
        # the timing origin. Never count settling time towards a recording deadline.
        started_ns = None
        last_received = None
        for index, due in enumerate(times_s):
            detail = (
                f"{self.automatic.current_a:g} A 老化中，记录 {index}/{len(times_s)}，"
                f"下一点 {due / divisor:g} {label}，{times_s[-1] / divisor:g} {label}下电"
            )
            while True:
                pause = self._await_automatic_resume(refresh_current=False)
                if pause is None or self._automatic_stop.is_set():
                    raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                if self.automatic_sample_recorder is not None:
                    self.automatic_sample_recorder.check_aging_writer()
                start += pause
                if pause and started_ns is not None:
                    started_ns = perf_counter_ns()
                with self._lock:
                    now = time.monotonic()
                    elapsed = now - start
                    if now - self.aging_feedback_at > 10:
                        self.aging_communication_fault = "老化电源超过 10 秒未更新回读，输出状态未知"
                        raise RuntimeError(self.aging_communication_fault)
                    received = self.latest_power_received_monotonic_s
                    if (self.power_meter_reader is None or not self.power_meter_reader.is_ready
                            or now - max(confirmed_at, received or confirmed_at) > freshness_s):
                        raise RuntimeError("老化模式功率计未就绪或读数超时")
                    if elapsed < 0:
                        self.automatic_detail = f"首点稳定中，剩余 {math.ceil(-elapsed)} 秒"
                    else:
                        if started_ns is None:
                            # Exclude in-flight reads, even on the same Windows clock tick.
                            started_ns = perf_counter_ns()
                        self.automatic_hold_started_at = start
                        self.automatic_detail = detail
                    if elapsed >= due:
                        if index + 1 < len(times_s) and elapsed >= times_s[index + 1]:
                            raise RuntimeError("错过老化记录点，停止测试以免重复记录")
                        reading = self.latest_power
                        if (received is not None and received >= start and reading is not None
                                and reading.transaction_started_monotonic_s >= start
                                and (reading.transaction_started_perf_ns is None
                                     or reading.transaction_started_perf_ns > started_ns)
                                and (last_received is None or received > last_received)):
                            if self._automatic_stop.is_set():
                                raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                            self._record_aging_power_sample(due, hold_start=start)
                            last_received = received
                            break
                        if elapsed >= times_s[-1]:
                            raise RuntimeError("到达老化结束时间，功率计没有新读数")
                next_due = times_s[index + 1] if index + 1 < len(times_s) else times_s[-1]
                deadline = 0. if elapsed < 0 else due if elapsed < due else next_due
                wait_s = min(0.05, deadline - elapsed)
                if self._automatic_stop.wait(wait_s):
                    raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")

            if index + 1 < len(times_s):
                wake.set()

    def _run_aging_cycle(self) -> None:
        settings = self.automatic.settings
        if not (self.power_supply_kind == "ch341" and settings and settings.aging_record_times_s):
            self._wait_for_aging_power_meter()
        currents = self.automatic.currents
        serial_ramp = settings and settings.aging_record_times_s and self.power_supply_kind in SERIAL_SUPPLY_KINDS
        delay = SERIAL_RAMP_INTERVAL_S if serial_ramp else AGING_RAMP_INTERVAL_S
        for index, current_a in enumerate(currents):
            self.automatic.current_index = index
            self.automatic.set_state(AutomaticTestState.SETTING_CURRENT)
            self.automatic_detail = f"老化升流：正在设置 {current_a:g} A"
            self._set_automatic_current(current_a)
            if index < len(currents) - 1 and not self._wait_automatic_duration(delay):
                raise RuntimeError(self.automatic_terminal_reason or f"{self._aging_label()}已停止")

        self.automatic.set_state(AutomaticTestState.WAITING_VOLTAGE)
        if settings is not None and settings.aging_record_times_s:
            self._run_timed_aging_hold(settings.aging_record_times_s)
            return
        self.automatic_hold_started_at = time.monotonic()
        self.automatic_detail = "已到达 20 A，不判稳，正在老化计时 2 小时"
        if not self._wait_automatic_duration(
            AGING_HOLD_DURATION_S,
            interval_s=AGING_POWER_SAMPLE_INTERVAL_S,
            on_interval=self._record_aging_power_sample,
        ):
            raise RuntimeError(self.automatic_terminal_reason or f"{self._aging_label()}已停止")

    def _run_automatic(self) -> None:
        try:
            settings = self.automatic.settings
            if settings is None:
                raise RuntimeError("自动测试配置不可用")

            if settings.aging_record_times_s:
                path = self.record_store.workbook_path.with_suffix(".aging.csv")
                schedule = self.record_store.current_session.settings.get("agingSchedule")
                unit = schedule["intervalUnit"] if schedule else "min"
                self.aging_archive = AgingArchive.begin(self._journal_root, self.record_store.current_session, path)
                self.automatic_sample_recorder = AutomaticSampleRecorder(path, aging_unit=unit)
                self.aging_recorder = self.automatic_sample_recorder
                self.automatic_sample_path = str(path)
            if self.power_supply_kind == "ch341":
                if settings.aging_record_times_s:
                    self._wait_for_aging_power_meter()
                with self.command_safety.command(self._automatic_command_generation):
                    if self._automatic_stop.is_set():
                        raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                    self.set_output({"enabled": True})

            if self._aging_test_selected():
                self._run_aging_cycle()
                self.safe_ramp_down()
                if self._automatic_stop.is_set():
                    raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                reason = f"{self._aging_label()}已完成并安全下电"
                if settings.aging_record_times_s:
                    self._close_automatic_sample_recorder()
                    self.record_store.complete_session(SessionStatus.COMPLETED, reason, shutdown_confirmed=True)
                    self._queue_automatic_export()
                else:
                    self.export_status = "idle"
                self.automatic.complete()
                self.automatic_terminal_outcome = "succeeded"
                self.automatic_terminal_reason = reason
                self.automatic_detail = reason
                self.notify("info", self._aging_label(), reason)
                return

            for index, current_a in enumerate(self.automatic.currents):
                self.automatic.current_index = index
                while True:
                    if self._automatic_stop.is_set():
                        raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                    try:
                        self._run_automatic_point(index, current_a, settings)
                        break
                    except PowerAdvanceBlocked:
                        # The previous point was already recorded. Do not retry
                        # a new current with the old point's revoked permission.
                        raise
                    except AutomaticPointRetry:
                        continue
                    except AutomaticPointQualityError as exc:
                        self._request_automatic_point_retry(
                            exc.validity,
                            str(exc),
                            hold_current=exc.hold_current,
                        )
                    except TimeoutError as exc:
                        self._request_automatic_point_retry(AttemptValidity.TIMEOUT, str(exc))
                    except Exception as exc:
                        if self._automatic_stop.is_set():
                            raise
                        self._request_automatic_point_retry(AttemptValidity.DEVICE_ERROR, str(exc))
                    try:
                        if self._await_automatic_resume() is None:
                            raise RuntimeError(self.automatic_terminal_reason or "自动测试已停止")
                    except AutomaticPointRetry:
                        continue

            self.safe_ramp_down()
            if self.power_drop_protection.tripped:
                # A trip while saving the final point must not become a pass.
                raise RuntimeError(self.automatic_terminal_reason or "功率保护触发")
            self.record_store.complete_session(
                SessionStatus.COMPLETED,
                "所有计划测试点均已保存",
                shutdown_confirmed=True,
            )
            self._close_automatic_sample_recorder()
            self._queue_automatic_export()
            self.automatic.complete()
            self._clear_automatic_pause()
            self.automatic_terminal_outcome = "succeeded"
            self.automatic_terminal_reason = "所有计划测试点均已保存"
            self.automatic_detail = "自动测试已安全完成，本地记录已保存"
        except Exception as exc:
            _LOGGER.exception("自动测试异常")
            reason = self.automatic_terminal_reason or str(exc)
            operator_stopped = reason in {
                "操作者提前结束测试",
                "急停",
                "自动测试已停止",
            }
            self.automatic_detail = reason
            self.automatic_terminal_reason = reason
            if self.aging_communication_fault:
                self.aging_communication_fault = "通信异常，正在保护下电"
            shutdown_confirmed = False
            try:
                if not (self._aging_test_selected() and self.shutdown_confirmed and self.shutdown_output_off_confirmed):
                    self.safe_ramp_down()
                shutdown_confirmed = True
            except Exception as shutdown_error:
                self.notify("error", "安全下电失败", str(shutdown_error))
                reason = f"{reason}；安全下电失败：{shutdown_error}"
                self.automatic_terminal_reason = reason
            self.automatic_terminal_outcome = (
                "shutdown_unconfirmed"
                if not shutdown_confirmed
                else "stopped_shutdown_confirmed"
                if operator_stopped
                else "aborted_shutdown_confirmed"
            )
            current_a = self.automatic.current_a
            if current_a is not None:
                validity = (
                    AttemptValidity.TIMEOUT
                    if isinstance(exc, TimeoutError)
                    else AttemptValidity.DEVICE_ERROR
                )
            try:
                if current_a is not None:
                    self.record_store.record_invalid_attempt(current_a, validity, reason)
                self.record_store.complete_session(
                    SessionStatus.SHUTDOWN_UNCONFIRMED
                    if not shutdown_confirmed
                    else SessionStatus.STOPPED_BY_OPERATOR
                    if operator_stopped
                    else SessionStatus.ABORTED_SAFELY,
                    reason,
                    shutdown_confirmed=shutdown_confirmed,
                )
            except SessionJournalError as journal_error:
                self.notify("error", "本地记录失败", str(journal_error))
            try:
                self._close_automatic_sample_recorder()
                self._queue_automatic_export()
            except Exception as sample_error:
                self.notify("error", "逐秒记录失败", str(sample_error))
                if settings and settings.aging_record_times_s:
                    self._queue_automatic_export()
            self.automatic.complete()
            self._clear_automatic_pause()

        finally:
            self._restore_manual_power_stability()
            self.automatic_finished_at = time.monotonic()

    def safe_ramp_down(self, *, auto_disconnect: bool = True) -> None:
        with self.command_safety.stopping(), self._safe_ramp_lock:
            release = auto_disconnect and self.backend.aging_worker
            # A stop and the automatic worker can finish the same run. Preserve
            # the actual OFF readback when the first caller already disconnected.
            if (release and self.power_supply_controller is None and self.shutdown_confirmed
                    and self.shutdown_output_off_confirmed):
                return
            # The emergency thread and the automatic worker both reach this
            # lock. Reuse only a verified OFF from this trip, never a failed one.
            protection = self.power_drop_protection.tripped and not self.manual_controls_allowed()
            if (protection and self.shutdown_requested
                    and self.shutdown_confirmed and self.shutdown_output_off_confirmed
                    and self.active_current_a == 0.0):
                return
            self._tdk_voltage_burst_stop.set()
            self._shutdown_measurement_candidate = None
            self._shutdown_off_acknowledged = False
            try:
                # A hung telemetry driver cannot be interrupted safely. Report unknown
                # and leave the output guard in place rather than issuing concurrent I/O.
                timed = self.automatic.settings and self.automatic.settings.aging_record_times_s
                if not self._supply_io_lock.acquire(timeout=3.0 if timed else -1):
                    raise TimeoutError("电源通信占用超时，未能发送下电命令，输出状态未知")
                try:
                    measured_current_a, output_off_confirmed = self._safe_ramp_down_impl(protection=protection)
                finally:
                    self._supply_io_lock.release()
            except Exception as exc:
                self._record_shutdown_result(
                    confirmed=False,
                    measured_current_a=self._shutdown_measurement_candidate,
                    output_off_confirmed=self._shutdown_off_acknowledged,
                    reason=str(exc),
                )
                raise
            self._record_shutdown_result(
                confirmed=True,
                measured_current_a=measured_current_a,
                output_off_confirmed=output_off_confirmed,
                reason="电源输出已确认关闭" if output_off_confirmed else "电流已确认归零",
            )
            if release and output_off_confirmed and measured_current_a is not None:
                with self._lock:
                    try:
                        self._release_power_supply()
                    except Exception as exc:
                        # An OFF acknowledgement and a transport close are separate results.
                        self.shutdown_reason = f"已确认下电，断开电源连接失败：{exc}"
                        self.notify("error", "断开电源失败", self.shutdown_reason)
                    else:
                        self.shutdown_reason = "已确认下电并断开电源连接"

    def _finish_serial_shutdown(self, supply: PowerSupply, *, clear_setpoint: bool) -> tuple[float, bool]:
        # Never infer OFF from a cached flag or from a zero-current reading.
        supply.set_output_enabled(False)
        self._shutdown_off_acknowledged = True
        try:
            if clear_setpoint:
                supply.set_current(0.0)
        finally:
            measured = self._wait_for_zero_output_current(supply)
        self.active_current_a = self.configuration["setCurrentA"] = 0.0
        return measured, True

    def _safe_ramp_down_impl(self, *, protection: bool) -> tuple[float | None, bool]:
        if self.power_supply_identity_error:
            raise RuntimeError("CH341 端口身份校验失败，禁止下发电流指令；请先安全断开")
        retry = self.shutdown_requested and not self.shutdown_confirmed
        supply = self._power_supply()
        if supply is None:
            if protection or (retry and self.power_drop_protection.tripped):
                raise RuntimeError("功率保护触发时电源连接丢失，无法确认下电")
            if self.automatic.state not in {AutomaticTestState.IDLE, AutomaticTestState.COMPLETED} and self._aging_test_selected():
                raise RuntimeError("老化电源连接丢失，无法确认下电")
            return None, True
        # Never issue an intermediate setpoint after a trip or a lost OFF acknowledgement.
        if protection or retry or self.aging_communication_fault:
            if self.power_supply_kind == "ch341":
                return self._switch_off_lpower(supply), True
            if self.power_supply_kind in SERIAL_SUPPLY_KINDS:
                return self._finish_serial_shutdown(supply, clear_setpoint=True)
        settings = self.automatic.settings
        if settings is None and self._serial_aging_selected():
            # Emergency shutdown before a run must not depend on a valid target.
            settings = AutomaticTestSettings(
                ramp_down_step_a=SERIAL_RAMP_STEP_A,
                ramp_down_interval_s=SERIAL_RAMP_INTERVAL_S,
                maximum_current_a=self._maximum_current_a(),
            )
        if settings is None:
            try:
                configured_step = float(self.configuration.get("rampDownStepA", 5.0))
            except (TypeError, ValueError):
                configured_step = 5.0
            if not math.isfinite(configured_step) or configured_step <= 0.0:
                configured_step = 5.0
            try:
                configured_interval = float(self.configuration.get("rampDownIntervalS", 1.1))
            except (TypeError, ValueError):
                configured_interval = 1.1
            if not math.isfinite(configured_interval) or configured_interval < 0.0:
                configured_interval = 1.1
            if self.power_supply_kind == "ch341":
                configured_interval = max(
                    configured_interval,
                    MIN_POWER_SUPPLY_COMMAND_INTERVAL_S,
                )
            settings = AutomaticTestSettings(
                ramp_down_step_a=configured_step,
                ramp_down_interval_s=configured_interval,
                maximum_current_a=self._maximum_current_a(),
            )
        start = max(0.0, float(self.active_current_a or 0.0))
        automatic_active = self.automatic.state not in {
            AutomaticTestState.IDLE,
            AutomaticTestState.COMPLETED,
        }
        if automatic_active:
            self.automatic.set_state(AutomaticTestState.RAMPING_DOWN)
        ramp_currents = build_ramp_down_currents(
            start,
            settings.ramp_down_step_a,
            maximum_current_a=settings.maximum_current_a,
        )
        read_current_during_ramp = self.power_supply_kind in SERIAL_SUPPLY_KINDS
        if not ramp_currents and self.power_supply_kind in SERIAL_SUPPLY_KINDS:
            ramp_currents = (0.0,)
        for current_a in ramp_currents:
            self._reserve_power_supply_command(wait=True, stopping=True)
            try:
                supply.set_current(current_a)
            except Exception:
                if self.power_supply_kind == "ch341":
                    break  # Try module OFF even when a ramp write fails.
                if self.power_supply_kind in SERIAL_SUPPLY_KINDS:
                    return self._finish_serial_shutdown(supply, clear_setpoint=True)
                raise
            self.active_current_a = current_a
            self.latest_power_supply_output_current_a = None
            if current_a > 0.0:
                if read_current_during_ramp:
                    read_current_during_ramp = self._refresh_live_power_supply_current(force=True)
                time.sleep(settings.ramp_down_interval_s)
        if self.power_supply_kind == "ch341":
            return self._switch_off_lpower(supply), True
        if self.power_supply_kind in SERIAL_SUPPLY_KINDS:
            return self._finish_serial_shutdown(supply, clear_setpoint=False)
        if not ramp_currents or ramp_currents[-1] != 0.0:
            supply.set_current(0.0)
        self.active_current_a = 0.0
        self.latest_power_supply_output_current_a = None
        self.configuration["setCurrentA"] = 0.0
        return None, True

    def pause_automatic(self) -> None:
        if self._automatic_stop.is_set() or self.automatic.state in {
            AutomaticTestState.IDLE, AutomaticTestState.COMPLETED,
            AutomaticTestState.PAUSED, AutomaticTestState.RAMPING_DOWN,
        }:
            raise ValueError("当前状态不能暂停")
        if self.automatic.state == AutomaticTestState.SAVING_POINT:
            self.automatic_detail = "当前测试点正在保存，保存完成后再暂停"
            return
        self._set_automatic_pause(
            "操作员暂停",
            kind="operator",
            hold_current=False,
            retry_point=False,
        )

    def resume_automatic(
        self,
        action: str = "retry_point",
        params: dict[str, Any] | None = None,
    ) -> None:
        with self._automatic_pause_lock:
            if self.automatic.state != AutomaticTestState.PAUSED or self._automatic_stop.is_set():
                raise ValueError("当前状态不能重试")
            pause_generation = self._automatic_pause_generation
        action_name = str(action)
        if action_name not in self.automatic_pause_actions:
            raise ValueError(f"当前暂停状态不允许执行：{action_name}")
        values = params or {}
        if action_name == "adjust_spectrum":
            from .command_safety import finite_number
            integration_time_us = finite_number(values.get("integrationTimeUs", 0), "integrationTimeUs")
            if not integration_time_us.is_integer():
                raise ValueError("积分时间必须是整数")
            integration_time_us = int(integration_time_us)
            if integration_time_us <= 0:
                raise ValueError("积分时间必须大于 0 μs")
            self.configuration["autoIntegration"] = False
            self.configuration["integrationTimeUs"] = integration_time_us
        self._automatic_retry_requested = action_name in {
            "adjust_spectrum",
            "recover_power_meter",
            "recover_spectrometer",
            "retry_point",
        }
        settings = self.automatic.settings
        if action_name == "recover_power_meter" and self.power_meter_reader is None:
            self.start_power_meter()
        if action_name == "recover_spectrometer" and self.spectrometer_reader is None:
            self.start_spectrometer()
        if settings is not None and settings.use_spectrometer and action_name in {
            "adjust_spectrum",
            "recover_spectrometer",
            "retry_point",
        }:
            if self.spectrometer_reader is None:
                self.start_spectrometer()
            if self.spectrometer_reader is not None:
                self.spectrometer_reader.use_fixed_integration_time(
                    int(self.configuration["integrationTimeUs"])
                )
        with self._automatic_pause_lock:
            if (self._automatic_stop.is_set() or self.automatic.state != AutomaticTestState.PAUSED
                    or pause_generation != self._automatic_pause_generation):
                raise RuntimeError("暂停状态已改变，不能恢复测试")
            self.automatic.set_state(self.automatic.paused_from_state)
            self.automatic.pause_reason = ""
            self._automatic_pause_holds_current = False
            self._automatic_pause_generation += 1
            self._clear_automatic_pause()
            self._automatic_command_generation = self.command_safety.token()
            self._automatic_resume.set()

    def request_emergency_stop(self, reason: str = "操作者提前结束测试") -> None:
        self.command_safety.invalidate()
        if self._automatic_thread is not None and self._automatic_thread.is_alive():
            if not self.automatic_terminal_reason:
                self.automatic_terminal_reason = reason
        self._automatic_stop.set()
        self._automatic_resume.set()
        self._start_emergency_ramp_down(reason)

    def end_automatic(self) -> None:
        with self.command_safety.stopping():
            self._end_automatic_impl()

    def _wait_for_shutdown_thread(self, thread: threading.Thread, error: str) -> None:
        # Keep the timeout for stalled commands, but allow a progressing ramp.
        while True:
            previous = self.active_current_a
            thread.join(30.0)
            if not thread.is_alive():
                return
            current = self.active_current_a
            if not (self.power_supply_kind in SERIAL_SUPPLY_KINDS
                    and self.automatic.settings
                    and self.automatic.state == AutomaticTestState.RAMPING_DOWN
                    and previous is not None and current is not None and 0 <= current < previous):
                raise RuntimeError(error)

    def _end_automatic_impl(self) -> None:
        self.request_emergency_stop()
        thread = self._automatic_thread
        if thread is not None:
            self._wait_for_shutdown_thread(thread, "自动测试安全下电超时，后台线程仍在运行")
        ramp_thread = self._emergency_ramp_thread
        if ramp_thread is not None:
            self._wait_for_shutdown_thread(ramp_thread, "电源安全降流超时，后台线程仍在运行")
        if not self.shutdown_confirmed:
            self.safe_ramp_down()

    def _reset_completed_automatic(
        self,
        *,
        clear_sn: bool,
        require_shutdown: bool = True,
    ) -> None:
        if self._automatic_thread is not None and self._automatic_thread.is_alive():
            raise ValueError("自动测试仍在运行，不能进入下一台")
        if self.automatic.state != AutomaticTestState.COMPLETED:
            raise ValueError("当前测试尚未结束")
        if require_shutdown and not self.shutdown_confirmed:
            raise RuntimeError("尚未确认安全下电，不能进入下一台")
        self._export_generation += 1
        self.automatic = AutomaticTestOrchestrator()
        self.record_store = self._new_record_store()
        self.power_drop_protection.reset()
        self.automatic_stability_generation = None
        self._automatic_integration_progress = None
        self._automatic_spectrum_generation = None
        self.automatic_stability_reading = None
        self.automatic_stable_hold_elapsed_s = 0.0
        if clear_sn:
            self.configuration["sn"] = ""
        self.automatic_detail = "请输入下一台产品 SN" if clear_sn else "准备重新测试"
        self.automatic_terminal_outcome = None
        self.automatic_terminal_reason = ""
        self.automatic_started_at = None
        self.automatic_finished_at = None
        self.automatic_run_context = None
        self._test_reference = None
        self.export_status = "idle"
        self.export_path = ""
        self.export_error = ""
        self.automatic_sample_path = ""
        self._clear_automatic_pause()
        self._clear_shutdown_result()
        self.reset_charts()
        self.backend.clear_transient_notices()

    def prepare_next_device(self) -> None:
        self._reset_completed_automatic(clear_sn=True)

    def retry_automatic_export(self, params: dict[str, Any]) -> None:
        if self.automatic.state != AutomaticTestState.COMPLETED:
            raise ValueError("测试结束后才能重新生成 Excel")
        output_dir = str(params.get("outputDir", "")).strip()
        if output_dir:
            self.configuration["outputDir"] = output_dir
            self.record_store.retarget_workbook(Path(output_dir))
        self._queue_automatic_export()
