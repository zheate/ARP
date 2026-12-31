"""Single-station hardware and automatic-test runtime."""

from __future__ import annotations

import math
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from combined_test.aging_archive import AgingTrend
from combined_test.automation import (
    AutomaticTestOrchestrator,
    AutomaticTestState,
    MIN_POWER_SUPPLY_COMMAND_INTERVAL_S,
    PowerDropProtectionDetector,
)
from combined_test.automatic_samples import AutomaticSampleRecorder
from combined_test.core import WavelengthStabilityDetector
from combined_test.device_interfaces import ControllerPowerSupply
from combined_test.devices import (
    PowerMeterDetectThread,
    PowerMeterReaderThread,
    SpectrometerReaderThread,
    create_ch341_controller,
)
from combined_test.ch341_ports import get_location_path_from_interface_path
from combined_test.excel_export import ExcelTestRecord
from combined_test.models import (
    PowerMeterReading,
    PowerMeterSettings,
    SpectrumFrame,
    SpectrometerReading,
    SpectrometerSettings,
)
from combined_test.persistence import save_spectrum_curve
from combined_test.record_store import (
    AttemptValidity,
    DeviceSnapshot,
    SessionRecordStore,
    SessionStatus,
)
from combined_test.runtime_logging import get_runtime_logger
from combined_test.spectrum import (
    SPECTRUM_CENTER_LOCK_HALF_RANGE_NM,
    SPECTRUM_CENTER_LOCK_REQUIRED_SAMPLES,
    SPECTRUM_CENTER_LOCK_TOLERANCE_NM,
)
from combined_test.spectrum_math import calculate_pib, pib_settings_error
from combined_test.tdk_power_supply import (
    TDK_BAUD_RATES,
    TdkLambdaPowerSupply,
    compensate_tdk_output_voltage,
)
from combined_test.ru_power_supply import RU_BAUD_RATES, RuPowerSupply
from combined_test.az_power_supply import AZ_BAUD_RATES, AZ_MAX_CURRENT_A, AZ_MAX_VOLTAGE_V, AzPowerSupply
from combined_test.cotek_power_supply import COTEK_MAX_CURRENT_A, COTEK_MAX_VOLTAGE_V, CotekIdentity, CotekPowerSupply
from combined_test.sorensen_xfr_power_supply import (
    XFR_BAUD_RATES, XFR_MAX_VOLTAGE_V, SorensenXfrPowerSupply,
)


from .errors import CommandRejected
from .workflow_access import WorkflowAccess
from .command_safety import CommandSafetyGate, finite_number
from .test_script_presets import normalize_script_presets
from combined_test.power_plateau import CONFIRM_S, LIMIT_PERCENT
from .power_point import PowerAdvanceBlocked, PowerPoint
from .station_automatic import AgingWriteUncertain
from .station_automatic import StationAutomaticMixin
from .power_meter_profiles import MEASUREMENT_CONFIGURATION_KEYS
from .power_meter_zero import PowerMeterRelativeZero
from .station_support import (
    AGING_TEST_SCRIPT_ID,
    TIMED_AGING_SCRIPT_ID,
    aging_record_times_s,
    DEFAULT_CONFIGURATION,
    SERIAL_SUPPLY_KINDS,
    SUPPLY_LABELS,
    VERIFIED_SHUTDOWN_SUPPLY_KINDS,
    AutomaticPointQualityError as _AutomaticPointQualityError,
    apply_aging_script_configuration as _apply_aging_script_configuration,
    default_pd_state as _default_pd_state,
    finite as _finite,
    normalize_device_serial as _normalize_device_serial,
    normalize_power_meter_configuration as _normalize_power_meter_configuration,
    spectrometer_label as _spectrometer_label,
)


_LOGGER = get_runtime_logger("headless_backend")
TDK_VOLTAGE_BURST_READ_COUNT = 5
TDK_VOLTAGE_BURST_INTERVAL_S = 0.2
OUTPUT_OFF_CURRENT_CONFIRM_TIMEOUT_S = 1.0
OUTPUT_OFF_CURRENT_CONFIRM_INTERVAL_S = 0.05
OUTPUT_OFF_CURRENT_TOLERANCE_A = 0.01
LPOWER_OUTPUT_OFF_CURRENT_TOLERANCE_A = 0.1
MANUAL_POWER_SUPPLY_REFRESH_INTERVAL_S = 1.0

class StationRuntime(StationAutomaticMixin):
    """Isolated hardware, automation, and measurement state for one test station."""

    def __init__(self, backend: HeadlessBackend, initial_config: dict[str, Any] | None = None) -> None:
        self.backend = backend
        self._lock = threading.RLock()
        self.command_safety = CommandSafetyGate()
        self.workflow_access = WorkflowAccess(self)

        self.configuration = dict(DEFAULT_CONFIGURATION)
        if initial_config:
            self.configuration.update({k: v for k, v in initial_config.items() if k in DEFAULT_CONFIGURATION})
            if "agingRecordMinutes" in initial_config and "agingSchedule" not in initial_config:
                # The former default is exactly 2 h / 5 min. Keep other saved
                # lists intact, especially a zero point or irregular intervals.
                legacy_default = ", ".join(str(i) for i in range(5, 121, 5))
                if initial_config["agingRecordMinutes"] == legacy_default:
                    self.configuration["agingRecordMinutes"] = ""
                else:
                    self.configuration["agingSchedule"] = None
            self.configuration["testTemperatureC"] = str(
                self.configuration.get("testTemperatureC", "") or ""
            ).strip()
            # Preserve the old combined PIB/center-wavelength settings when
            # loading a configuration saved before editable result specs.
            if "centerWavelengthSpecNm" not in initial_config and "pibCenterWavelengthNm" in initial_config:
                self.configuration["centerWavelengthSpecNm"] = self.configuration["pibCenterWavelengthNm"]
            if "centerWavelengthToleranceNm" not in initial_config and "pibHalfRangeNm" in initial_config:
                self.configuration["centerWavelengthToleranceNm"] = self.configuration["pibHalfRangeNm"]
        self.power_meter_configuration_migrated = _normalize_power_meter_configuration(
            self.configuration
        )

        if str(self.configuration.get("selectedScriptId", "standard")) == AGING_TEST_SCRIPT_ID:
            if str(self.configuration.get("powerSupplyKind", "ch341")).lower() == "ch341":
                _apply_aging_script_configuration(self.configuration)
            else:
                self.configuration["selectedScriptId"] = "standard"
                self.configuration["currentPlanMode"] = "range"


        self.power_supply_controller: Any | None = None
        self.cotek_identities: dict[str, CotekIdentity] = {}
        self.power_supply_kind = str(self.configuration["powerSupplyKind"])
        self.active_current_a: float | None = 0.0
        self.connected_ch341_port: dict[str, Any] | None = None
        self.power_supply_identity_error = ""
        self.latest_power_supply_input_voltage_v: float | None = None
        self.latest_power_supply_output_voltage_v: float | None = None
        self.latest_power_supply_output_current_a: float | None = None
        self._last_live_current_read_at: float | None = None
        self._last_manual_power_supply_refresh_at: float | None = None
        self._manual_power_supply_refresh_thread: threading.Thread | None = None
        self._tdk_voltage_burst_stop = threading.Event()
        self._tdk_voltage_burst_thread: threading.Thread | None = None
        self.latest_power_supply_temperature_c: float | None = None
        self._last_power_supply_command_at: float | None = None

        self.power_meter_detect_thread: PowerMeterDetectThread | None = None
        self.power_meter_reader: PowerMeterReaderThread | None = None
        self.power_meter_error = ""
        self.power_meter_zero = PowerMeterRelativeZero(self)
        self.latest_power: PowerMeterReading | None = None
        self.latest_power_received_monotonic_s: float | None = None
        self.latest_power_sampled_at_utc: str | None = None
        self.power_stable_started_elapsed_s: float | None = None
        self.power_stable_elapsed_s: int | None = None
        self.power_points: deque[dict[str, float]] = deque(maxlen=1_200)
        self.power_drop_protection = PowerDropProtectionDetector()
        self._expected_power_meter_stop = False

        self.spectrometer_reader: SpectrometerReaderThread | None = None
        self.spectrometer_error = ""
        self.latest_spectrometer_reading: SpectrometerReading | None = None
        self.latest_spectrum: SpectrumFrame | None = None
        self.latest_spectrum_received_monotonic_s: float | None = None
        self.latest_spectrum_sampled_at_utc: str | None = None
        self.spectrum_revision = 0
        self.spectrum_grid_revision = 0
        self._last_spectrum_owner: str | None = None
        self._last_spectrum_grid: list[float] = []
        self.spectrum_center_candidate_nm: float | None = None
        self.spectrum_center_candidate_count = 0
        self.spectrum_centroid_candidate_nm: float | None = None
        self.spectrum_centroid_candidate_count = 0
        self.spectrum_center_locked_nm: float | None = None
        self.wavelength_stability_detector = WavelengthStabilityDetector(3.0, 0.2)
        self.latest_wavelength_stable = False
        self.latest_wavelength_span_nm = math.inf

        self.stable_power_points: dict[float, float] = {}
        self.efficiency_points: dict[float, float] = {}
        self.aging_power_points = AgingTrend()
        self.aging_recovery = None
        self.aging_archive = None
        self.aging_recorder = None
        self.aging_feedback_at = None
        self.aging_communication_fault = ""
        self.aging_monitor_stop = threading.Event()
        self.series_revisions = {
            "power": 0,
            "stable": 0,
            "aging": 0,
            "spectrum": 0,
            "pd": 0,
        }
        self.pending_manual_stable_current_a: float | None = None
        self.pending_manual_stability_generation: int | None = None
        self.recorded_manual_stable_current_a: float | None = None
        self.recorded_manual_stability_generation: int | None = None
        self._manual_stable_power_before_capture: tuple[float, float | None] | None = None
        self._manual_voltage_timer_generation = 0
        self.manual_current_request_a: float | None = None
        self.manual_power_stopping = False
        self.manual_capture: dict[str, Any] = {
            "state": "idle", "detail": "施加电流后等待功率稳定", "currentA": None,
        }
        self._manual_voltage_due_at: float | None = None

        self.automatic = AutomaticTestOrchestrator()
        self._power_point: PowerPoint | None = None
        self._manual_voltage_pending: tuple[float, float, int] | None = None
        self.automatic_stability_generation: int | None = None
        self._automatic_spectrum_generation: int | None = None
        self._automatic_integration_progress: dict[str, Any] | None = None
        self.automatic_stability_reading: PowerMeterReading | None = None
        self.automatic_stable_hold_elapsed_s = 0.0
        self.automatic_detail = "准备测试"
        self.status_message = "准备测试"
        self.automatic_started_at: float | None = None
        self.automatic_finished_at: float | None = None
        self.automatic_run_context: dict[str, str] | None = None
        self.automatic_hold_started_at: float | None = None
        self.automatic_terminal_outcome: str | None = None
        self.automatic_terminal_reason = ""
        self.shutdown_requested = False
        self.shutdown_confirmed = False
        self.shutdown_measured_current_a: float | None = None
        self._shutdown_measurement_candidate: float | None = None
        self._shutdown_off_acknowledged = False
        self.shutdown_output_off_confirmed = False
        self.shutdown_reason = ""
        self.automatic_sample_path = ""
        self.automatic_sample_recorder: AutomaticSampleRecorder | None = None
        self._diagnostic_export_lock = threading.Lock()
        self._manual_save_lock = threading.Lock()
        journal_root = (
            self.backend.settings.path.parent
            / "test-records"
            / "station-1"  # Keep existing journal paths readable after migration.
        )
        self._journal_root = journal_root
        self.record_store = self._new_record_store()
        self._automatic_thread: threading.Thread | None = None
        self._automatic_stop = threading.Event()
        self._automatic_resume = threading.Event()
        self._automatic_resume.set()
        self._automatic_retry_requested = False
        self._automatic_retry_reason = ""
        self._automatic_pause_holds_current = False
        self._automatic_pause_lock = threading.RLock()
        self._automatic_pause_generation = 0
        self.automatic_pause_kind: str | None = None
        self.automatic_pause_started_at_utc: str | None = None
        self.automatic_pause_deadline_at_utc: str | None = None
        self.automatic_pause_actions: tuple[str, ...] = ()
        self._emergency_ramp_thread: threading.Thread | None = None
        self._emergency_ramp_thread_lock = threading.Lock()
        self._lpower_switching = False
        self._safe_ramp_lock = threading.RLock()
        self._supply_io_lock = threading.RLock()
        self._expected_spectrometer_stop = False
        self._test_reference: Any | None = None
        self.export_status: str = "idle"
        self.export_path: str = ""
        self.export_error: str = ""
        self._export_generation = 0

        # PD acquisition is a station-owned resource just like the power
        # meter and spectrometer.  Keep its mutable state behind its own lock
        # because acquisition callbacks run on a worker thread.
        self._pd_lock = threading.RLock()
        self.pd_state = _default_pd_state()
        self._pd_devices: list[Any] = []
        self._pd_reader: Any | None = None
        self._pd_detect_thread: _DeviceDiscoveryThread | None = None

    def notify(
        self,
        level: str,
        title: str,
        message: str,
        *,
        code: str = "",
    ) -> None:
        self.backend.notify(
            level,
            title,
            message,
            code=code,
        )

    def _new_record_store(self) -> SessionRecordStore:
        return SessionRecordStore(self._journal_root)

    def manual_controls_allowed(self) -> bool:
        return self.automatic.state in {
            AutomaticTestState.IDLE,
            AutomaticTestState.COMPLETED,
        }

    @staticmethod
    def measurement_freshness(
        *,
        received_at_monotonic_s: float | None,
        sampled_at_utc: str | None,
        running: bool,
        interval_ms: float,
        valid: bool,
        saturated: bool = False,
    ) -> dict[str, Any]:
        if received_at_monotonic_s is None or sampled_at_utc is None or not valid:
            return {"sampledAt": sampled_at_utc, "ageMs": None, "quality": "invalid"}
        # Whole-second age is sufficient for operators and avoids turning an
        # otherwise unchanged snapshot into a fresh WebView IPC message at 5 Hz.
        age_ms = int(max(0.0, time.monotonic() - received_at_monotonic_s)) * 1_000
        live_limit_ms = max(1_000, int(max(0.0, interval_ms) * 3.0))
        invalid_limit_ms = max(5_000, live_limit_ms * 3)
        if running and age_ms <= live_limit_ms:
            quality = "saturated" if saturated else "live"
        elif age_ms <= invalid_limit_ms:
            quality = "stale"
        else:
            quality = "invalid"
        return {"sampledAt": sampled_at_utc, "ageMs": age_ms, "quality": quality}

    def shutdown_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "requested": self.shutdown_requested,
                "confirmed": self.shutdown_confirmed,
                "measuredCurrentA": _finite(self.shutdown_measured_current_a),
                "outputOffConfirmed": self.shutdown_output_off_confirmed,
                "reason": self.shutdown_reason,
            }

    def _record_shutdown_result(
        self,
        *,
        confirmed: bool,
        measured_current_a: float | None,
        output_off_confirmed: bool,
        reason: str,
    ) -> None:
        with self._lock:
            self.shutdown_requested = True
            self.shutdown_confirmed = confirmed
            self.shutdown_measured_current_a = measured_current_a
            self.shutdown_output_off_confirmed = output_off_confirmed
            self.shutdown_reason = reason
        if confirmed and output_off_confirmed and self.aging_recovery is not None:
            self.aging_recovery.confirmed()

    def _clear_shutdown_result(self) -> None:
        with self._lock:
            self.shutdown_requested = False
            self.shutdown_confirmed = False
            self.shutdown_measured_current_a = None
            self.shutdown_output_off_confirmed = False
            self.shutdown_reason = ""

    def _require_output_safety(self) -> None:
        if self.power_supply_kind in VERIFIED_SHUTDOWN_SUPPLY_KINDS and self.shutdown_requested and not self.shutdown_confirmed:
            raise CommandRejected("shutdown_unconfirmed", "电源安全下电尚未确认，请先执行归零下电并确认成功")

    def _power_supply(self) -> ControllerPowerSupply | None:
        return ControllerPowerSupply(self.power_supply_controller) if self.power_supply_controller is not None else None

    def _require_power_supply(self) -> ControllerPowerSupply:
        supply = self._power_supply()
        if supply is None:
            raise CommandRejected("device_not_connected", "请先连接电源控制器")
        if self.power_supply_identity_error:
            raise RuntimeError(f"电源状态异常：{self.power_supply_identity_error}")
        return supply

    def _power_supply_command_delay(self) -> float:
        """Read the remaining CH341 interval while holding the supply I/O lock."""
        if self.power_supply_kind != "ch341":
            return 0.0
        previous = self._last_power_supply_command_at
        return (
            0.0
            if previous is None
            else max(0.0, MIN_POWER_SUPPLY_COMMAND_INTERVAL_S - (time.monotonic() - previous))
        )

    def _wait_power_supply_command_interval(self, remaining: float) -> None:
        automatic_active = self.automatic.state not in {
            AutomaticTestState.IDLE,
            AutomaticTestState.COMPLETED,
        }
        if automatic_active:
            if self._automatic_stop.wait(remaining):
                raise RuntimeError("自动测试已停止")
        else:
            time.sleep(remaining)

    def _reserve_power_supply_command(self, *, wait: bool, stopping: bool = False) -> None:
        """Keep CH341 commands outside the controller's unsafe 1.1 s window."""
        if self.power_supply_kind != "ch341":
            return
        remaining = self._power_supply_command_delay()
        if remaining > 0.0:
            if not wait:
                raise RuntimeError(f"电源命令过快，请等待 {remaining:.1f} 秒后重试")
            if stopping:
                time.sleep(remaining)
            else:
                self._wait_power_supply_command_interval(remaining)
        self._last_power_supply_command_at = time.monotonic()

    def _start_tdk_voltage_read_burst(self) -> None:
        """Read five display values after a current write, without blocking state."""
        self._tdk_voltage_burst_stop.set()
        stop = threading.Event()
        self._tdk_voltage_burst_stop = stop
        controller = self.power_supply_controller

        def read_burst() -> None:
            for index in range(TDK_VOLTAGE_BURST_READ_COUNT):
                if stop.is_set():
                    return
                started = time.monotonic()
                with self._supply_io_lock:
                    if (
                        stop.is_set()
                        or controller is not self.power_supply_controller
                        or self.command_safety.capture() < 0
                    ):
                        return
                    try:
                        voltage_v = float(ControllerPowerSupply(controller).read_output_voltage())
                        value = voltage_v if math.isfinite(voltage_v) else None
                    except Exception:
                        value = None
                        _LOGGER.debug("TDK 加电后电压读取失败", exc_info=True)
                    if stop.is_set():
                        return
                    self.latest_power_supply_output_voltage_v = value
                # The serial and state locks are free throughout the interval.
                if index < TDK_VOLTAGE_BURST_READ_COUNT - 1 and stop.wait(
                    max(0.0, TDK_VOLTAGE_BURST_INTERVAL_S - (time.monotonic() - started))
                ):
                    return

        self._tdk_voltage_burst_thread = threading.Thread(
            target=read_burst, name="tdk-voltage-burst", daemon=True,
        )
        self._tdk_voltage_burst_thread.start()

    def refresh_manual_power_supply_in_background(self) -> None:
        """Schedule display telemetry under the station lock; never wait for I/O."""
        if (
            self.power_supply_kind not in SERIAL_SUPPLY_KINDS
            or self.power_supply_controller is None
            or not self.manual_controls_allowed()
            or self.workflow_access.owner == "automatic"
            or self.manual_power_stopping
            or self.manual_current_request_a is not None
            or self.command_safety.capture() < 0
        ):
            return
        worker = self._manual_power_supply_refresh_thread
        if worker is not None and worker.is_alive():
            return
        now = time.monotonic()
        previous = self._last_manual_power_supply_refresh_at
        if previous is not None and now - previous < MANUAL_POWER_SUPPLY_REFRESH_INTERVAL_S:
            return
        self._last_manual_power_supply_refresh_at = now
        controller = self.power_supply_controller
        generation = self.command_safety.capture()
        if generation < 0:
            return

        def read_feedback() -> None:
            # Skip busy serial links. Do not hold station state during a read:
            # snapshots, acquisition callbacks and safety commands need that lock.
            supply = ControllerPowerSupply(controller)
            for reader, cache_name, label in (
                (supply.read_output_current, "latest_power_supply_output_current_a", "电流"),
                (supply.read_output_voltage, "latest_power_supply_output_voltage_v", "电压"),
            ):
                if not self._supply_io_lock.acquire(blocking=False):
                    return
                try:
                    if (
                        controller is not self.power_supply_controller
                        or generation != self.command_safety.capture()
                        or not self.manual_controls_allowed()
                        or self.workflow_access.owner == "automatic"
                        or self.manual_power_stopping
                        or self.manual_current_request_a is not None
                    ):
                        return
                    try:
                        measured = float(reader())
                        value = measured if math.isfinite(measured) else None
                    except Exception:
                        value = None
                        _LOGGER.debug("手动模式实时%s读取失败", label, exc_info=True)
                    if (
                        controller is self.power_supply_controller
                        and generation == self.command_safety.capture()
                    ):
                        setattr(self, cache_name, value)
                        if cache_name == "latest_power_supply_output_current_a":
                            self._last_live_current_read_at = time.monotonic()
                finally:
                    # Give waiting writes and safety operations a chance between reads.
                    self._supply_io_lock.release()

        self._manual_power_supply_refresh_thread = threading.Thread(
            target=read_feedback, name="manual-power-supply-refresh", daemon=True,
        )
        self._manual_power_supply_refresh_thread.start()

    def _refresh_live_power_supply_current(self, *, force: bool = False) -> bool:
        """Refresh TDK telemetry without waiting for another hardware operation.

        CH341 reads consume the same guarded command slots as current writes,
        so its live display follows active_current_a instead.
        """
        if self.power_supply_kind not in SERIAL_SUPPLY_KINDS or not self._supply_io_lock.acquire(blocking=False):
            return False
        try:
            now = time.monotonic()
            previous = self._last_live_current_read_at
            if not force and previous is not None and now - previous < 0.2:
                return True
            self._last_live_current_read_at = now
            measured = float(self._require_power_supply().read_output_current())
            if not math.isfinite(measured):
                self.latest_power_supply_output_current_a = None
                return False
            self.latest_power_supply_output_current_a = measured
            return True
        except Exception:
            self.latest_power_supply_output_current_a = None
            # Telemetry must never interrupt safe ramp-down. The final zero
            # current verification remains mandatory in safe_ramp_down.
            _LOGGER.debug("实时电流读取失败", exc_info=True)
            return False
        finally:
            self._supply_io_lock.release()

    def _device_snapshots(self) -> tuple[DeviceSnapshot, ...]:
        ch341 = self.connected_ch341_port or {}
        return (
            DeviceSnapshot(
                role="电源",
                kind=self.power_supply_kind,
                resource=(
                    str(self.configuration.get(f"{self.power_supply_kind}Resource", ""))
                    if self.power_supply_kind in SERIAL_SUPPLY_KINDS
                    else str(ch341.get("locationPath", self.configuration.get("ch341SelectedLocationPath", "")))
                ),
                detail=str(ch341.get("name", "")),
                settings=({
                    "serialNumber": self.power_supply_controller.serial_number,
                    "address": self.power_supply_controller.address,
                    "voltageV": self.power_supply_controller.applied_voltage_v,
                } if isinstance(self.power_supply_controller, (CotekPowerSupply, AzPowerSupply)) else None),
            ),
            DeviceSnapshot(
                role="功率计",
                kind=str(self.configuration.get("powerMeterDriverKind", "")),
                resource=str(self.configuration.get("powerMeterResource", "")),
            ),
            DeviceSnapshot(
                role="光谱仪",
                kind="Ocean Insight" if self.configuration.get("spectrometerResource") else "",
                resource=str(self.configuration.get("spectrometerResource", "")),
            ),
        )


    def configure(self, params: dict[str, Any]) -> None:
        with self._lock:
            params = self.backend.power_meter_profiles.protect_configuration(dict(params))
            candidate = dict(self.configuration)
            kind = str(params.get("powerSupplyKind", candidate["powerSupplyKind"])).lower()
            if kind not in SUPPLY_LABELS:
                raise ValueError(f"未知电源类型：{kind}")
            selected_script_id = str(
                params.get("selectedScriptId", candidate["selectedScriptId"])
            )
            if selected_script_id == AGING_TEST_SCRIPT_ID and kind != "ch341":
                raise ValueError("AU 老化测试仅支持 CH341 电源")

            if "ch341PortBindings" in params:
                raw_bindings = params["ch341PortBindings"]
                if not isinstance(raw_bindings, list):
                    raise ValueError("ch341PortBindings 必须是列表")
                cleaned_bindings = []
                seen_paths = set()
                seen_names = set()
                for item in raw_bindings:
                    if not isinstance(item, dict):
                        raise ValueError("端口绑定项必须是对象")
                    loc = str(item.get("locationPath", "")).strip()
                    name = str(item.get("name", "")).strip()
                    if not loc:
                        raise ValueError("locationPath 不能为空")
                    if not name:
                        raise ValueError("工位名称不能为空")
                    if loc in seen_paths:
                        raise ValueError(f"存在重复的 locationPath: {loc}")
                    if name in seen_names:
                        raise ValueError(f"存在重复的工位名称: {name}")
                    seen_paths.add(loc)
                    seen_names.add(name)
                    cleaned_bindings.append({"locationPath": loc, "name": name})

                if self.power_supply_controller is not None and cleaned_bindings != candidate.get("ch341PortBindings", []):
                    raise ValueError("请先断开电源，再修改端口绑定")
                params["ch341PortBindings"] = cleaned_bindings

            if "ch341SelectedLocationPath" in params:
                selected_loc = str(params["ch341SelectedLocationPath"]).strip()
                if self.power_supply_controller is not None and selected_loc != candidate.get("ch341SelectedLocationPath", ""):
                    raise ValueError("请先断开电源，再切换设备通道")
                params["ch341SelectedLocationPath"] = selected_loc

            if self.power_supply_controller is not None and kind != self.power_supply_kind:
                raise ValueError("请先断开电源，再切换控制器类型")
            if self.power_supply_controller is not None:
                connection_keys = {
                    "tdk": ("tdkResource", "tdkBaudRate"),
                    "ru": ("ruResource", "ruBaudRate", "ruAddress"),
                    "xfr": ("xfrResource", "xfrBaudRate"),
                    "az": ("azResource", "azBaudRate", "azAddress"),
                    "cotek": ("cotekResource", "cotekAddress"),
                }.get(kind, ())
                if any(key in params and params[key] != candidate[key] for key in connection_keys):
                    raise ValueError("请先断开电源，再修改串口参数")

            if "testTemperatureC" in params:
                params["testTemperatureC"] = str(params["testTemperatureC"] or "").strip()

            for key in DEFAULT_CONFIGURATION:
                if key in params:
                    candidate[key] = params[key]
            if "agingRecordMinutes" in params and "agingSchedule" not in params:
                candidate["agingSchedule"] = None
            if candidate.get("agingSchedule") is not None:
                candidate["agingRecordMinutes"] = ""
            if selected_script_id == AGING_TEST_SCRIPT_ID:
                _apply_aging_script_configuration(candidate)
            elif selected_script_id == TIMED_AGING_SCRIPT_ID:
                candidate["currentPlanMode"] = "range"
                aging_record_times_s(candidate)

            candidate["testScriptPresets"] = normalize_script_presets(candidate["testScriptPresets"])
            preset_id = candidate["selectedScriptPresetId"]
            if not isinstance(preset_id, str) or (preset_id and not any(
                preset["id"] == preset_id for preset in candidate["testScriptPresets"]
            )):
                raise ValueError("所选参数脚本不存在")

            if "powerMeterResource" in params or "powerMeterDriverKind" in params:
                _normalize_power_meter_configuration(
                    candidate,
                    self.backend.power_meter_options,
                )

            if "spectrometerResource" in params:
                resource_str = str(candidate.get("spectrometerResource", "")).strip()
                match = re.search(r"(?:设备\s*ID|ID|Device\s*ID)\s*[:：]?\s*(\d+)", resource_str, re.IGNORECASE)
                if match:
                    candidate["spectrometerDeviceId"] = int(match.group(1))
                elif not resource_str:
                    candidate["spectrometerDeviceId"] = None

            mode = str(candidate["currentPlanMode"]).lower()
            if mode not in {"range", "custom"}:
                raise ValueError("currentPlanMode must be range or custom")
            points = candidate["customCurrentPoints"]
            if not isinstance(points, list):
                raise ValueError("customCurrentPoints must be a list")
            candidate["powerSupplyKind"] = kind
            candidate["currentPlanMode"] = mode
            self.backend.power_meter_profiles.resolve_configuration(candidate, self.configuration)
            self._validate_configuration(candidate)
            if self.spectrometer_reader is not None and any(
                candidate[key] != self.configuration[key] for key in ("pibCenterWavelengthNm", "pibHalfRangeNm")
            ):
                raise ValueError("请先停止光谱采集，再修改 PIB 波段并重新开始采集")
            if kind != "cotek" or candidate["cotekAddress"] != self.configuration["cotekAddress"]:
                self.cotek_identities.clear()
            self.configuration = candidate
            self.power_supply_kind = kind

    @staticmethod
    def _validate_configuration(candidate: dict[str, Any]) -> None:
        positive = {
            "powerMeterWavelengthNm", "softwareGain", "powerMeterIntervalMs", "integrationTimeUs",
            "spectrometerIntervalMs", "spectrumAverageFrames", "pibCenterWavelengthNm", "pibHalfRangeNm",
            "centerWavelengthSpecNm", "fwhmMaximumNm", "stableWindowS", "currentStepA", "pointTimeoutS", "rampDownStepA",
        }
        current_fields = {"setCurrentA", "initialCurrentA", "targetCurrentA", "currentStepA", "rampDownStepA"}
        for key, default in DEFAULT_CONFIGURATION.items():
            if isinstance(default, bool):
                if not isinstance(candidate[key], bool):
                    raise ValueError(f"{key} 必须是 JSON 布尔值")
            elif isinstance(default, (int, float)):
                maximum = 100.0 if key == "pibMinimumPercent" else (
                    20.0 if candidate["powerSupplyKind"] == "ch341" and key in current_fields else None
                )
                if key == "xfrVoltageV":
                    maximum = XFR_MAX_VOLTAGE_V
                elif key == "azVoltageV":
                    maximum = AZ_MAX_VOLTAGE_V
                elif key == "cotekVoltageV":
                    maximum = COTEK_MAX_VOLTAGE_V
                elif key == "cotekAddress":
                    maximum = 7
                value = finite_number(candidate[key], key, maximum=maximum)
                if key == "rampDownStepA" and candidate["powerSupplyKind"] == "az":
                    AzPowerSupply.validate_plan_current(value)
                if key == "rampDownStepA" and candidate["powerSupplyKind"] == "cotek":
                    CotekPowerSupply.validate_current(value)
                if key in positive and value <= 0:
                    raise ValueError(f"{key} 必须大于 0")
                if isinstance(default, int):
                    if not value.is_integer():
                        raise ValueError(f"{key} 必须是整数")
                    value = int(value)
                candidate[key] = value
        if error := pib_settings_error(candidate["pibCenterWavelengthNm"], candidate["pibHalfRangeNm"]):
            raise ValueError(error)
        device_id = candidate.get("spectrometerDeviceId")
        if device_id is not None:
            value = finite_number(device_id, "spectrometerDeviceId")
            if not value.is_integer():
                raise ValueError("spectrometerDeviceId 必须是整数")
            candidate["spectrometerDeviceId"] = int(value)
        cleaned_points = []
        for point in candidate["customCurrentPoints"]:
            if not isinstance(point, dict):
                raise ValueError("自定义电流点必须是对象")
            cleaned_points.append({
                "currentA": finite_number(point.get("currentA"), "currentA", maximum=20 if candidate["powerSupplyKind"] == "ch341" else None),
                "dwellS": finite_number(point.get("dwellS", 0), "dwellS"),
            })
        candidate["customCurrentPoints"] = cleaned_points
        if candidate["tdkBaudRate"] not in TDK_BAUD_RATES:
            raise ValueError("TDK 波特率不在支持范围内")
        if candidate["azBaudRate"] not in AZ_BAUD_RATES:
            raise ValueError("格平波特率不在手册支持范围内")
        if not 1 <= candidate["azAddress"] <= 15:
            raise ValueError("格平地址必须为 1–15，禁止广播地址 0")
        if candidate["ruBaudRate"] not in RU_BAUD_RATES:
            raise ValueError("RU 波特率不在手册支持范围内")
        if not 1 <= candidate["ruAddress"] <= 255:
            raise ValueError("RU 地址必须为 1–255，禁止广播地址 0")
        if candidate["xfrBaudRate"] not in XFR_BAUD_RATES:
            raise ValueError("XFR 波特率不在手册支持范围内")

    def connect_power_supply(self) -> None:
        with self._lock:
            if self.power_supply_controller is not None:
                return
            kind = self.power_supply_kind
            if self.backend.power_supply_detect_thread is not None and kind in self.backend.aliases.pins:
                raise RuntimeError("电源正在识别，请等待识别完成后再连接")
            binding = self.backend.aliases.check(kind, self.configuration)
            if kind in SERIAL_SUPPLY_KINDS:
                # Changing baud rate can clear the displayed scan kind mid-probe.
                if kind in {"tdk", "cotek", "az"} and self.backend.power_supply_detect_thread is not None:
                    raise RuntimeError(f"电源正在识别，请等待识别完成后再连接 {kind.upper()}")
                resource = str(self.configuration[f"{kind}Resource"]).strip()
                if not resource:
                    raise ValueError("请选择电源串口资源")
                if kind == "az":
                    supply = AzPowerSupply(resource, self.configuration["azBaudRate"], self.configuration["azAddress"],
                                           bus_pool=self.backend.az_bus,
                                           check_enable=self.command_safety.check)
                    binding = binding or self.backend.aliases.selected(kind)
                elif kind == "cotek":
                    supply = CotekPowerSupply(resource, self.configuration["cotekAddress"],
                                              check_enable=self.command_safety.check,
                                              identity=self.cotek_identities.pop(resource, None))
                elif kind == "xfr":
                    supply = SorensenXfrPowerSupply(resource, self.configuration["xfrBaudRate"])
                elif kind == "ru":
                    supply = RuPowerSupply(resource, self.configuration["ruBaudRate"], self.configuration["ruAddress"])
                else:
                    supply = TdkLambdaPowerSupply(resource, baud_rate=self.configuration["tdkBaudRate"])
                connected, detail = supply.connect_device(0)
                if not connected:
                    raise RuntimeError(str(detail))
                if kind in {"az", "cotek"} and binding and supply.serial_number.strip().upper() != binding.serial:
                    supply.disconnect_device()
                    raise RuntimeError(f"{kind.upper()} 序列号与绑定设备不符，请重新识别电源")
                self.power_supply_controller = supply
                self.power_supply_identity_error = ""
                try:
                    measured_current_a = float(supply.read_output_current())
                    self.active_current_a = 0.0 if kind in {"xfr", "cotek", "az"} else measured_current_a
                    self.latest_power_supply_output_current_a = measured_current_a
                except Exception:
                    supply.disconnect_device()
                    self.power_supply_controller = None
                    raise
                self._clear_shutdown_result()
                # Only restore the verification after all live reads succeeded.
                if kind == "cotek":
                    self.cotek_identities[resource] = supply.identity
                if kind in {"cotek", "az"} and supply.output_enabled:
                    # Do not adopt a setpoint from before the current session.
                    self._record_shutdown_result(
                        confirmed=False, measured_current_a=measured_current_a, output_off_confirmed=False,
                        reason=f"连接时 {kind.upper()} 输出已开启，请先关闭输出",
                    )
                self.notify("info", "电源连接", detail if kind in {"cotek", "az"} else f"{kind.upper()} 电源已连接：{resource}")
                return

            # CH341 connection
            selected_loc = str(self.configuration.get("ch341SelectedLocationPath", "")).strip()
            if not selected_loc:
                raise ValueError("请先选择 CH341 物理端口")
            # Always rescan immediately before opening: CH341 DLL indices are
            # enumeration-order handles and can swap after USB re-enumeration.
            self.backend.scan_ch341()
            if self.backend.ch341_discovery_state == "error":
                raise RuntimeError(self.backend.ch341_scan_error or "CH341 扫描失败")
            desc = next((d for d in self.backend.ch341_descriptors if d.location_path == selected_loc), None)
            if desc is None:
                raise RuntimeError(f"指定的 CH341 设备端口离线或未在线：{selected_loc}")

            target_index = desc.device_index
            name = f"Device {target_index}"
            controller = create_ch341_controller(device_index=target_index)
            # The power controller used by this application requires the same
            # 20 kHz mode as the legacy/main implementation.  Merely creating
            # the wrapper does not open the CH341 device.
            controller.set_i2c_speed(0)
            connected, detail = controller.connect_device(target_index)
            if not connected:
                raise RuntimeError(str(detail))

            # Verify the physical port again after opening.  DLL indices can
            # change when Windows re-enumerates multiple CH341 adapters.
            try:
                actual_iface = controller.get_device_interface_path(target_index)
                actual_loc = get_location_path_from_interface_path(actual_iface)
                if actual_loc != selected_loc:
                    raise RuntimeError(
                        f"端口复核不一致（期望 {selected_loc}，实际 {actual_loc}）"
                    )
            except Exception as exc:
                disconnect_error = ""
                try:
                    disconnected = bool(controller.disconnect_device())
                except Exception as close_exc:
                    disconnected = False
                    disconnect_error = str(close_exc)
                if not disconnected:
                    error = f"连接后端口校验失败：{exc}；设备关闭失败"
                    if disconnect_error:
                        error += f"：{disconnect_error}"
                    self.power_supply_controller = controller
                    self.connected_ch341_port = {
                        "locationPath": selected_loc,
                        "name": f"Device {target_index}",
                        "deviceIndex": target_index,
                    }
                    self.power_supply_identity_error = error
                    raise RuntimeError(error) from exc
                raise RuntimeError(f"连接后端口校验失败：{exc}") from exc

            self.connected_ch341_port = {
                "locationPath": selected_loc,
                "name": name,
                "deviceIndex": target_index,
            }
            self.power_supply_controller = controller
            self.power_supply_identity_error = ""
            self.active_current_a = None
            self._clear_shutdown_result()
            self._last_power_supply_command_at = None
            self.notify("info", "电源连接", f"CH341 Device {target_index} 已连接")

    def _maximum_current_a(self) -> float | None:
        if self.power_supply_kind == "ch341":
            return 20.0
        if self.power_supply_kind == "az":
            return AZ_MAX_CURRENT_A
        if self.power_supply_kind == "cotek":
            return COTEK_MAX_CURRENT_A
        if self.power_supply_kind == "ru":
            return getattr(self.power_supply_controller, "maximum_current_a", None)
        return None

    def disconnect_power_supply(self) -> None:
        # All shutdown paths acquire the ramp lock before station or I/O locks.
        with self.command_safety.stopping(), self._safe_ramp_lock, self._lock:
            self._tdk_voltage_burst_stop.set()
            if self.power_supply_controller is None:
                return
            self._invalidate_manual_power_capture("电源断开，未完成的测试点已取消")
            if self.power_supply_kind == "ch341" and self.power_supply_identity_error:
                # A post-open port identity mismatch forbids current commands,
                # but must never make the retained handle impossible to close.
                ControllerPowerSupply(self.power_supply_controller).disconnect()
                self.power_supply_controller = None
                self.connected_ch341_port = None
                self.active_current_a = 0.0
                self.power_supply_identity_error = ""
                self._last_power_supply_command_at = None
                self._manual_voltage_timer_generation += 1
                self.notify("info", "电源断开", "身份异常的 CH341 控制器已断开")
                return
            measured_current_a: float | None = None
            if self.power_supply_kind in VERIFIED_SHUTDOWN_SUPPLY_KINDS:
                self.safe_ramp_down(auto_disconnect=False)
                measured_current_a = self.latest_power_supply_output_current_a
            self._release_power_supply()
            if self.automatic.state == AutomaticTestState.COMPLETED:
                self._record_shutdown_result(
                    confirmed=True,
                    measured_current_a=measured_current_a,
                    output_off_confirmed=True,
                    reason="电源控制器已安全断开",
                )
            self.notify("info", "电源断开", "电源控制器已安全断开")

    def _release_power_supply(self) -> None:
        """Release only after shutdown; caller owns the ramp and station locks."""
        with self._supply_io_lock:
            ControllerPowerSupply(self.power_supply_controller).disconnect()
        self.power_supply_controller = None
        self.connected_ch341_port = None
        self.active_current_a = 0.0
        self.power_supply_identity_error = ""
        self.latest_power_supply_input_voltage_v = None
        self.latest_power_supply_output_voltage_v = None
        self.latest_power_supply_output_current_a = None
        self.latest_power_supply_temperature_c = None
        self._last_power_supply_command_at = None
        self._manual_voltage_timer_generation += 1
        self.pending_manual_stable_current_a = None
        self.pending_manual_stability_generation = None
        if self.backend.aging_worker:
            self.backend.aging_voltage_sent = None

    def set_manual_current(self, params: dict[str, Any]) -> None:
        """Wait for one safe command slot; shutdown invalidates this request."""
        with self.command_safety.command():
            current_a = finite_number(params.get("currentA"), "电流")
            with self._lock:
                self.command_safety.check()
                self.manual_current_request_a = current_a
            try:
                self.set_current(params, wait_for_slot=True)
            finally:
                with self._lock:
                    self.manual_current_request_a = None

    def safe_manual_power_down(self) -> None:
        # Invalidate queued writes before waiting for any state or device lock.
        with self.command_safety.stopping():
            with self._lock:
                if not self.manual_controls_allowed():
                    raise RuntimeError("硬件控制权由自动测试持有；请先结束并安全下电")
                self.manual_power_stopping = True
                self.manual_current_request_a = None
                self._invalidate_manual_power_capture("安全下电，未完成的测试点已取消")
            try:
                self.safe_ramp_down()
            finally:
                with self._lock:
                    self.manual_power_stopping = False

    def _advance_ready(self, point: PowerPoint, *, automatic: bool) -> bool:
        """Called under the state and supply locks immediately before a write."""
        now = time.monotonic()
        args = (self.latest_power, self.power_meter_reader, self._automatic_pause_generation, now)
        if (point.recorded_epoch is not None and self.active_current_a == point.current_a
                and self.automatic.state == AutomaticTestState.SETTING_CURRENT):
            if point.live(*args, point.recorded_epoch):
                return True
            if automatic and not self._automatic_stop.is_set() and point.can_reconfirm(*args):
                if now >= point.reconfirm_deadline:
                    raise PowerAdvanceBlocked(f"{point.current_a:g} A 升流前重新判稳超时，取消升流")
                if point.review_progress(*args)[0] == "ready":
                    return True
                self.automatic_detail = f"保持 {point.current_a:g} A，升流前复核功率"
                return False
        raise PowerAdvanceBlocked("升流前功率失稳或采样中断，取消升流")

    def set_current(self, params: dict[str, Any], *, wait_for_slot: bool = False) -> None:
        with self.command_safety.command():
            current_a = finite_number(params.get("currentA"), "电流")
            if current_a < 0.0:
                raise ValueError("电流设定值不能为负数")
            waiting_point = None
            while True:
                # Preserve the shared state -> I/O lock order. Do not retain
                # either lock during the interval: snapshots and acquisitions
                # need state, while emergency shutdown needs the I/O lock.
                with self._lock:
                    self.command_safety.check()
                    if waiting_point is not None and (
                        self._power_point is not waiting_point or self._automatic_stop.is_set()
                    ):
                        raise PowerAdvanceBlocked("重新判稳中断，取消升流")
                    if current_a > 0:
                        self._require_output_safety()
                    if self._lpower_switching:
                        raise ValueError("模块正在切换输出")
                    if self.power_supply_kind == "ch341" and current_a > 20.0:
                        raise ValueError("CH341 最大电流不能超过 20 A")
                    supply = self._require_power_supply()
                    if self.power_supply_kind in {"cotek", "az"} and current_a > 0 and supply.output_enabled:
                        supply.controller.require_voltage(self.configuration[f"{self.power_supply_kind}VoltageV"])
                    if self.power_supply_kind == "ch341" and current_a > 0 and not supply.output_enabled:
                        raise ValueError("请先开启 LPOWER 模块输出")
                    with self._supply_io_lock:
                        remaining = self._power_supply_command_delay()
                        ready = not wait_for_slot or remaining <= 0.0
                        if ready:
                            # A power reading may arrive while waiting for a command slot.
                            # The frame callback and the actual write share this state lock.
                            point = self._power_point
                            if point is not None and current_a > point.current_a:
                                ready = self._advance_ready(point, automatic=wait_for_slot)
                                if not ready:
                                    waiting_point = point
                                    remaining = .05
                        if ready:
                            self._reserve_power_supply_command(wait=False)
                            self.command_safety.check()
                            if not (self.power_supply_kind in VERIFIED_SHUTDOWN_SUPPLY_KINDS and self.shutdown_requested
                                    and not self.shutdown_confirmed):
                                self._clear_shutdown_result()
                            try:
                                supply.set_current(current_a)
                            except ValueError:
                                raise
                            except Exception as exc:
                                if (self.power_supply_kind == "ch341" and wait_for_slot
                                        and self.automatic.settings and self.automatic.settings.aging_record_times_s):
                                    raise AgingWriteUncertain(str(exc)) from exc
                                if self.power_supply_kind in {"xfr", "cotek", "az"}:
                                    self._record_shutdown_result(confirmed=False, measured_current_a=None,
                                                                 output_off_confirmed=False, reason=str(exc))
                                raise
                            self.latest_power_supply_output_current_a = None
                            self._last_live_current_read_at = None
                            if self.power_supply_kind in SERIAL_SUPPLY_KINDS:
                                self._tdk_voltage_burst_stop.set()
                                self.latest_power_supply_output_voltage_v = None
                    if ready:
                        self._power_point = None
                        if self.power_meter_reader is not None and not self._aging_test_selected():
                            previous = self.latest_power
                            reference = (previous.power_w if previous and current_a > 0
                                         and self.active_current_a != current_a else None)
                            expect_response = getattr(self.power_meter_reader, "expect_response", None)
                            if expect_response is not None:
                                expect_response(reference)
                        self.active_current_a = current_a
                        self.configuration["setCurrentA"] = current_a
                        if self.automatic.state in {AutomaticTestState.IDLE, AutomaticTestState.COMPLETED}:
                            cancelled = self.manual_capture["state"] in {"waiting_stable", "waiting_voltage", "reading_voltage", "validating"}
                            self._rollback_manual_stable_power()
                            self.pending_manual_stable_current_a = current_a
                            self.recorded_manual_stable_current_a = None
                            self.recorded_manual_stability_generation = None
                            self.efficiency_points.pop(current_a, None)
                            self._manual_voltage_timer_generation += 1
                            self.pending_manual_stability_generation = (
                                self.power_meter_reader.reset_stability_window()
                                if self.power_meter_reader is not None
                                else None
                            )
                            detail = "等待功率稳定" if self.power_meter_reader else "等待功率计采集；开始采集后请重新施加电流"
                            if cancelled:
                                detail = "电流已改变，上一测试点已取消；" + detail
                            if current_a <= 0:
                                detail = "电流已归零，未完成的测试点已取消"
                            self._set_manual_capture("waiting_stable" if current_a > 0 else "cancelled", detail, current_a)
                        transition = (self.automatic.state == AutomaticTestState.SETTING_CURRENT
                                      and self.automatic.current_a != current_a)
                        timed_ramp = (self.automatic.state == AutomaticTestState.SETTING_CURRENT
                                      and self.automatic.settings and self.automatic.settings.aging_record_times_s)
                        if self.power_supply_kind in SERIAL_SUPPLY_KINDS and not transition and not timed_ramp:
                            self._start_tdk_voltage_read_burst()
                        return
                if waiting_point is not None:
                    if self._automatic_stop.wait(remaining):
                        raise PowerAdvanceBlocked("重新判稳中断，取消升流")
                else:
                    self._wait_power_supply_command_interval(remaining)
                # Another command or a disconnect may have won the slot while
                # we waited. Recheck the gate, controller and interval together.

    def set_voltage(self, params: dict[str, Any]) -> None:
        with self.command_safety.command(), self._lock:
            voltage_v = finite_number(params.get("voltageV"), "电压")
            if self.power_supply_kind not in SERIAL_SUPPLY_KINDS:
                raise ValueError("当前电源不支持设置电压")
            self._require_output_safety()
            supply = self._require_power_supply()
            with self._supply_io_lock:
                self.command_safety.check()
                self._clear_shutdown_result()
                try:
                    supply.set_voltage(voltage_v)
                except ValueError:
                    raise
                except Exception as exc:
                    if self.power_supply_kind in {"xfr", "cotek", "az"}:
                        self._record_shutdown_result(confirmed=False, measured_current_a=None,
                                                     output_off_confirmed=False, reason=str(exc))
                    raise
            self.configuration[f"{self.power_supply_kind}VoltageV"] = voltage_v

    def _wait_for_zero_output_current(
        self, supply: ControllerPowerSupply, *, failure_message: str = "无法确认电源输出电流已归零",
    ) -> float:
        """Confirm current after output-off; callers hold the supply I/O lock.

        Retry only valid, finite residual readings. Never repeat device writes
        or hide communication failures while waiting for feedback to settle.
        """
        ch341 = self.power_supply_kind == "ch341"
        tolerance_a = LPOWER_OUTPUT_OFF_CURRENT_TOLERANCE_A if ch341 else OUTPUT_OFF_CURRENT_TOLERANCE_A
        deadline = time.monotonic() + OUTPUT_OFF_CURRENT_CONFIRM_TIMEOUT_S
        self._shutdown_measurement_candidate = None
        reads = 0
        while True:
            self._reserve_power_supply_command(wait=True, stopping=True)
            measured_current_a = float(supply.read_output_current())
            reads += 1
            self._shutdown_measurement_candidate = measured_current_a
            self.latest_power_supply_output_current_a = measured_current_a
            if not math.isfinite(measured_current_a):
                raise RuntimeError(f"{failure_message}：{measured_current_a:.3f} A")
            if abs(measured_current_a) <= tolerance_a:
                if reads > 1:
                    _LOGGER.info("关机后电流回读符合阈值 | current_a=%.6f | reads=%d", measured_current_a, reads)
                return measured_current_a
            # The first CH341 read already consumes a 1.1 s command slot,
            # longer than the serial timeout. Recheck once at the next slot.
            if ch341:
                if reads == 1:
                    _LOGGER.warning("LPOWER 关机后首次回读超限，等待复读 | current_a=%.3f", measured_current_a)
                    continue
                raise RuntimeError(
                    f"{failure_message}：{measured_current_a:.3f} A"
                    f"（两次回读均超出 ±{tolerance_a:.3f} A）"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"{failure_message}：{measured_current_a:.3f} A")
            time.sleep(min(OUTPUT_OFF_CURRENT_CONFIRM_INTERVAL_S, remaining))

    def _switch_off_lpower(self, supply: ControllerPowerSupply) -> float:
        """Caller owns the supply I/O lock. OFF must also work during a stop."""
        self._shutdown_measurement_candidate = None
        self._reserve_power_supply_command(wait=True, stopping=True)
        # Never present pre-OFF samples as feedback from this command.
        self.latest_power_supply_output_voltage_v = None
        self.latest_power_supply_output_current_a = None
        supply.set_output_enabled(False)
        measured = self._wait_for_zero_output_current(supply)
        self.active_current_a = 0.0
        self.configuration["setCurrentA"] = 0.0
        return measured

    def _prepare_zero_output(self, supply: ControllerPowerSupply) -> None:
        self._reserve_power_supply_command(wait=True)
        self.command_safety.check()
        supply.set_current(0.0)
        self.active_current_a = 0.0
        self.configuration["setCurrentA"] = 0.0
        self._manual_voltage_timer_generation += 1
        self._reserve_power_supply_command(wait=True)
        measured = float(supply.read_output_current())
        self.latest_power_supply_output_current_a = measured
        if not math.isfinite(measured) or abs(measured) > 0.01:
            raise RuntimeError(f"开启输出已取消：电源电流未归零，当前实测 {measured:.3f} A")

    def _set_lpower_output(self, supply: ControllerPowerSupply, enabled: bool) -> None:
        # Both module batches accept the same commands. Never infer their
        # power-on default from the CH341 connection or from a zero reading.
        if enabled:
            try:
                with self._supply_io_lock:
                    self._reserve_power_supply_command(wait=True)
                    self.command_safety.check()
                    previously_enabled = supply.output_enabled
                    supply.set_output_enabled(True)
                    if previously_enabled is not True:
                        self.active_current_a = None
                    self.latest_power_supply_output_current_a = None
                    self.latest_power_supply_output_voltage_v = None
            except Exception as exc:
                enable_error = exc
            else:
                self._clear_shutdown_result()
                return
        else:
            enable_error = None

        try:
            with self._supply_io_lock:
                measured = self._switch_off_lpower(supply)
        except Exception as exc:
            reason = f"模块关机未确认：{exc}"
            if enable_error is not None:
                reason = f"{enable_error}；{reason}"
            self._record_shutdown_result(confirmed=False, measured_current_a=self._shutdown_measurement_candidate,
                                         output_off_confirmed=False, reason=reason)
            raise RuntimeError(reason) from exc
        self._record_shutdown_result(
            confirmed=True, measured_current_a=measured, output_off_confirmed=True,
            reason=f"已发送关机命令，电流回读 {measured:.3f} A，符合 {LPOWER_OUTPUT_OFF_CURRENT_TOLERANCE_A:g} A 阈值",
        )
        if enable_error is not None:
            raise enable_error

    def set_output(self, params: dict[str, Any]) -> None:
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是 JSON 布尔值")
        guard = self.command_safety.command() if enabled else self.command_safety.stopping()
        with guard, self._safe_ramp_lock:
            if self.power_supply_kind != "ch341":
                self._set_serial_output(enabled)
                return
            with self._lock:
                supply = self._require_power_supply()
                if enabled:
                    self.command_safety.check()
                    self._require_output_safety()
                self._invalidate_manual_power_capture("切换输出，未完成的测试点已取消")
                self._lpower_switching = True
            try:
                self._set_lpower_output(supply, enabled)
            finally:
                with self._lock:
                    self._lpower_switching = False

    def _set_serial_output(self, enabled: bool) -> None:
        with self._lock:
            supply = self._require_power_supply()
            measured_current_a: float | None = None
            self._tdk_voltage_burst_stop.set()
            with self._supply_io_lock:
                if enabled:
                    self.command_safety.check()
                    self._require_output_safety()
                    if self.power_supply_kind in {"cotek", "az"}:
                        if supply.output_enabled is not False:
                            raise ValueError(f"请先确认 {self.power_supply_kind.upper()} 输出已关闭")
                        supply.controller.require_voltage(self.configuration[f"{self.power_supply_kind}VoltageV"])
                    self._invalidate_manual_power_capture("开启输出前归零，未完成的测试点已取消")
                    self._prepare_zero_output(supply)
                    self.command_safety.check()
                    self._clear_shutdown_result()
                try:
                    supply.set_output_enabled(enabled)
                except Exception as exc:
                    if self.power_supply_kind in VERIFIED_SHUTDOWN_SUPPLY_KINDS:
                        self._record_shutdown_result(confirmed=False, measured_current_a=None,
                                                     output_off_confirmed=False, reason=str(exc))
                    raise
                if not enabled and self.power_supply_kind in SERIAL_SUPPLY_KINDS:
                    self._invalidate_manual_power_capture("输出已关闭，未完成的测试点已取消")
                    self._shutdown_measurement_candidate = None
                    try:
                        # Turn output off first, then clear the stored hardware
                        # setpoint so a later enable cannot restore the old current.
                        supply.set_current(0.0)
                        # Output is already off. Allow current feedback to settle
                        # without replaying the write or changing the shutdown ramp.
                        measured_current_a = self._wait_for_zero_output_current(
                            supply, failure_message="输出已关闭，但无法确认电流归零",
                        )
                    except Exception as exc:
                        if self.power_supply_kind in VERIFIED_SHUTDOWN_SUPPLY_KINDS:
                            self._record_shutdown_result(confirmed=False, measured_current_a=self._shutdown_measurement_candidate,
                                                         output_off_confirmed=True, reason=str(exc))
                        raise
                    self.active_current_a = 0.0
                    self.configuration["setCurrentA"] = 0.0
                    self._manual_voltage_timer_generation += 1
            if self.automatic.state == AutomaticTestState.COMPLETED or (
                self.power_supply_kind in VERIFIED_SHUTDOWN_SUPPLY_KINDS and not enabled
            ):
                if enabled:
                    self._clear_shutdown_result()
                else:
                    self._record_shutdown_result(
                        confirmed=True,
                        measured_current_a=measured_current_a,
                        output_off_confirmed=True,
                        reason="电源输出已手动关闭",
                    )

    def read_power_supply(self, params: dict[str, Any]) -> None:
        with self._lock:
            supply = self._require_power_supply()
            if self._lpower_switching:
                raise ValueError("模块正在切换输出")
            value_name = str(params.get("value", ""))
            readers: dict[str, tuple[Callable[[], float], str, str, str]] = {
                "inputVoltage": (
                    supply.read_input_voltage,
                    "输入电压",
                    "V",
                    "latest_power_supply_input_voltage_v",
                ),
                "outputVoltage": (
                    supply.read_output_voltage,
                    "输出电压",
                    "V",
                    "latest_power_supply_output_voltage_v",
                ),
                "outputCurrent": (
                    supply.read_output_current,
                    "输出电流",
                    "A",
                    "latest_power_supply_output_current_a",
                ),
                "temperature": (
                    supply.read_temperature,
                    "模块温度",
                    "°C",
                    "latest_power_supply_temperature_c",
                ),
            }
            operation = readers.get(value_name)
            if operation is None:
                raise ValueError("未知电源读取项")
            if self.power_supply_kind != "ch341" and value_name in {"inputVoltage", "temperature"}:
                raise ValueError("当前电源不支持该读取项")
            reader, label, unit, cache_name = operation
            with self._supply_io_lock:
                self._reserve_power_supply_command(wait=False)
                measured = float(reader())
            if not math.isfinite(measured):
                raise RuntimeError(f"电源返回的{label}不是有效数值")
            setattr(self, cache_name, measured)
            self.notify("info", "电源读取", f"{label}：{measured:.2f} {unit}")
            if value_name == "outputVoltage" and self.automatic.state in {
                AutomaticTestState.IDLE,
                AutomaticTestState.COMPLETED,
            }:
                self._record_manual_voltage_point(measured)

    def start_power_meter(self) -> None:
        with self._lock:
            if self.power_meter_reader is not None:
                return
            resource = str(self.configuration["powerMeterResource"]).strip()
            if not resource:
                raise ValueError("请先选择功率计资源")

            if self.backend.power_meter_detect_thread is not None and "powerMeter" in self.backend.aliases.pins:
                raise RuntimeError("功率计正在识别，请等待识别完成")
            self.backend.aliases.check("powerMeter", self.configuration)
            self.backend.power_meter_profiles.require_ready()

            settings = PowerMeterSettings(
                resource=resource,
                wavelength_nm=float(self.configuration["powerMeterWavelengthNm"]),
                interval_ms=int(self.configuration["powerMeterIntervalMs"]),
                software_gain=float(self.configuration["softwareGain"]),
                stable_window_s=CONFIRM_S,
                stability_limit_percent=LIMIT_PERCENT,
                driver_kind=str(self.configuration.get("powerMeterDriverKind", "caihuang")),
                serial_number=str(self.configuration.get("powerMeterSerialNumber", "")),
                relative_zero_offset_w=self.power_meter_zero.snapshot()["offsetW"],
            )
            tec = self.backend.tec.snapshot()
            reader = PowerMeterReaderThread(settings, reserved_serial_resources=(
                *self.backend.reserved_resources,
                str(getattr(self.power_supply_controller, "resource", "")),
                str(tec["resource"]) if tec["connected"] else "",
            ))
            if self.automatic.state in {AutomaticTestState.IDLE, AutomaticTestState.COMPLETED}:
                self._invalidate_manual_power_capture("功率计已启动，请重新施加电流以记录测试点")
                self.stable_power_points.clear()
                self.efficiency_points.clear()
                self.pending_manual_stable_current_a = None
                self.pending_manual_stability_generation = None
                self.recorded_manual_stable_current_a = None
                self.recorded_manual_stability_generation = None
                self.series_revisions["stable"] += 1
            self.power_meter_reader = reader
            self.power_meter_error = ""
            self.latest_power = None
            self.latest_power_received_monotonic_s = None
            self.latest_power_sampled_at_utc = None
            self.power_stable_started_elapsed_s = None
            self.power_stable_elapsed_s = None
            self.power_points.clear()
            self.series_revisions["power"] += 1
            reader.reading.connect(self._on_power_reading)
            reader.ready.connect(self._on_power_ready)
            reader.failed.connect(self._on_power_failed)
            reader.status.connect(
                lambda msg: self.backend.set_status(
                    str(msg)
                )
            )
            reader.finished.connect(self._on_power_finished)
            reader.start()

    def stop_power_meter(self) -> None:
        self._invalidate_manual_power_capture()
        reader = self.power_meter_reader
        if reader is not None:
            self._expected_power_meter_stop = True
            try:
                reader.stop()
                reader.wait(3_000)
            finally:
                self._expected_power_meter_stop = False

    def _on_power_reading(self, reading: PowerMeterReading) -> None:
        with self._lock:
            received_at = time.monotonic()
            point = self._power_point
            if point is not None and self.automatic.state not in {
                AutomaticTestState.IDLE, AutomaticTestState.COMPLETED, AutomaticTestState.RAMPING_DOWN,
            }:
                reading = point.observe(reading, received_at, self._automatic_pause_generation)
            previous = self.latest_power
            # Count only observed, consecutive stable samples in the same
            # measurement window. Snapshot refreshes never advance this clock.
            gap_limit_s = max(1.0, float(self.configuration["powerMeterIntervalMs"]) * 3.0 / 1000.0)
            continuous = (
                previous is not None
                and previous.stable
                and previous.connection_generation == reading.connection_generation
                and previous.stability_generation == reading.stability_generation
                and 0.0 < reading.elapsed_s - previous.elapsed_s <= gap_limit_s
                and self.latest_power_received_monotonic_s is not None
                and 0.0 <= received_at - self.latest_power_received_monotonic_s <= gap_limit_s
            )
            if not reading.stable or not math.isfinite(reading.power_w) or not math.isfinite(reading.elapsed_s):
                self.power_stable_started_elapsed_s = None
                self.power_stable_elapsed_s = None
            else:
                if not continuous or self.power_stable_started_elapsed_s is None:
                    self.power_stable_started_elapsed_s = reading.elapsed_s
                self.power_stable_elapsed_s = math.floor(max(0.0, reading.elapsed_s - self.power_stable_started_elapsed_s))
            self.latest_power = reading
            if (
                self.automatic.state in {
                    AutomaticTestState.WAITING_STABLE,
                    AutomaticTestState.WAITING_VOLTAGE,
                }
                and reading.stability_generation == self.automatic_stability_generation
            ):
                self.automatic_stability_reading = reading
            self.latest_power_received_monotonic_s = received_at
            self.latest_power_sampled_at_utc = datetime.now(timezone.utc).isoformat(
                timespec="milliseconds"
            )
            self.power_points.append({"elapsedS": reading.elapsed_s, "powerW": reading.power_w})
            self.series_revisions["power"] += 1
            automatic_active = self.automatic.state in {
                AutomaticTestState.SETTING_CURRENT,
                AutomaticTestState.WAITING_STABLE,
                AutomaticTestState.WAITING_VOLTAGE,
                AutomaticTestState.SAVING_POINT,
                AutomaticTestState.PAUSED,
            }
            current_a = float(self.active_current_a or 0.0)
            manual_mode = self.automatic.state in {AutomaticTestState.IDLE, AutomaticTestState.COMPLETED}
            pending = self._manual_voltage_pending
            if pending is not None:
                finished, voltage, generation = pending
                if not manual_mode or not reading.stable or generation != self._manual_voltage_timer_generation:
                    self._manual_voltage_pending = None
                elif reading.transaction_started_monotonic_s >= finished:
                    self._manual_voltage_pending = None
                    try:
                        self._record_manual_voltage_point(voltage, timer_generation=generation)
                    except Exception as exc:
                        self._rollback_manual_stable_power()
                        self._set_manual_capture("failed", f"测试点未暂存：{exc}", current_a)
                        self.notify("error", "手动效率记录", str(exc))
            if manual_mode and not reading.stable:
                manual_current_a = self.recorded_manual_stable_current_a
                if (
                    manual_current_a is not None
                    and manual_current_a == current_a
                    and self.recorded_manual_stability_generation == reading.stability_generation
                    and manual_current_a not in self.efficiency_points
                ):
                    self._manual_voltage_timer_generation += 1
                    self._rollback_manual_stable_power()
                    self.recorded_manual_stable_current_a = None
                    self.recorded_manual_stability_generation = None
                    self.pending_manual_stable_current_a = manual_current_a
                    self.pending_manual_stability_generation = (
                        self.power_meter_reader.reset_stability_window()
                        if self.power_meter_reader is not None
                        else None
                    )
                    self._set_manual_capture("waiting_stable", "功率稳定中断，重新等待稳定", manual_current_a)
            if (automatic_active and current_a > 0.0 and not self._automatic_stop.is_set()
                    and self.command_safety.capture() >= 0):
                result = self.power_drop_protection.observe(reading.power_w, reading.elapsed_s)
                if result.triggered and result.reference_power_w is not None:
                    drop_percent = result.drop_w / result.reference_power_w * 100.0
                    reason = (
                        f"功率从 {result.reference_power_w:.6g} W 降至 {reading.power_w:.6g} W，"
                        f"下降 {drop_percent:.1f}%"
                    )
                    self.automatic_terminal_reason = reason
                    self.request_emergency_stop(reason)
                    self.notify(
                        "error",
                        "功率保护",
                        f"检测到功率异常下降，正在立即安全下电：{reason}",
                        code="power_protection",
                    )
        if manual_mode and reading.stable:
            self._capture_manual_stable_point(reading)

    def capture_panel_point(self, params: dict[str, Any]) -> None:
        current_a = finite_number(params.get("currentA"), "面板电流")
        voltage_v = params.get("voltageV")
        if voltage_v is not None:
            voltage_v = finite_number(voltage_v, "面板电压")
        if current_a <= 0 or voltage_v == 0:
            raise ValueError("面板电流必须大于零；面板电压可以留空，填写时必须大于零")
        with self._lock:
            if self.power_supply_controller is not None:
                raise ValueError("请先断开软件连接的电源")
            reader = self.power_meter_reader
            if reader is None or not reader.is_ready or self._expected_power_meter_stop:
                raise ValueError("请先开始功率采集")
            if not str(self.configuration["sn"]).strip():
                raise ValueError("请填写产品 SN")

            # The operator confirms stability by clicking Record. Commit the
            # latest live measurements under the station lock.
            self.command_safety.check()
            now = time.monotonic()
            reading = self.latest_power
            received_at = self.latest_power_received_monotonic_s
            live_limit_s = max(1.0, float(self.configuration["powerMeterIntervalMs"]) * 3.0 / 1_000)
            if (reading is None or not math.isfinite(reading.power_w)
                    or received_at is None or not 0 <= now - received_at <= live_limit_s):
                raise ValueError("暂无有效的实时功率读数，请检查功率计后重试")
            frame = None
            spectrometer = self.spectrometer_reader
            if spectrometer is not None:
                if not spectrometer.is_ready or self._expected_spectrometer_stop:
                    raise ValueError("请等待光谱仪就绪")
                frame = self.latest_spectrum
                received_at = self.latest_spectrum_received_monotonic_s
                interval_s = self.configuration["spectrometerIntervalMs"] / 1_000
                exposure_us = frame.integration_time_us if frame is not None else None
                exposure_s = (exposure_us or self.configuration["integrationTimeUs"]) / 1_000_000
                live_limit_s = max(1.0, 3.0 * (interval_s + exposure_s))
                if (frame is None or not frame.integration_ready or received_at is None
                        or not 0 <= now - received_at <= live_limit_s):
                    raise ValueError("暂无有效的实时光谱，请检查光谱仪后重试")
            try:
                self._queue_manual_point(
                    current_a, reading.power_w, None, frame,
                    voltage_v if voltage_v is not None else math.nan, math.nan,
                )
            except Exception as exc:
                self._set_manual_capture("failed", f"测试点未暂存：{exc}", current_a, source="panel")
                raise

    def _capture_manual_stable_point(self, reading: PowerMeterReading) -> None:
        with self._lock:
            if self.latest_power is not reading or self.automatic.state not in {
                AutomaticTestState.IDLE, AutomaticTestState.COMPLETED,
            }:
                return
            current_a = self.pending_manual_stable_current_a
            generation = self.pending_manual_stability_generation
            if current_a is None or current_a <= 0.0 or current_a != self.active_current_a:
                return
            if generation is not None and reading.stability_generation != generation:
                return
            power_w = self._stable_power_w(reading)
            self._manual_stable_power_before_capture = (current_a, self.stable_power_points.get(current_a))
            self.stable_power_points[current_a] = power_w
            self.efficiency_points.pop(current_a, None)
            self.pending_manual_stable_current_a = None
            self.pending_manual_stability_generation = None
            self.recorded_manual_stable_current_a = current_a
            self.recorded_manual_stability_generation = reading.stability_generation
            self.series_revisions["stable"] += 1
            self._manual_voltage_timer_generation += 1
            timer_generation = self._manual_voltage_timer_generation
            read_delay_s = 0.0 if self.power_supply_kind in SERIAL_SUPPLY_KINDS else 5.0
            if read_delay_s:
                self._set_manual_capture("waiting_voltage", "功率已稳定，等待读取电压", current_a)
                self._manual_voltage_due_at = time.monotonic() + read_delay_s
            else:
                self._set_manual_capture("reading_voltage", "功率已稳定，正在读取输出电压", current_a)

        def read_final_voltage() -> None:
            if read_delay_s:
                time.sleep(read_delay_s)
            if (
                timer_generation != self._manual_voltage_timer_generation
                or self.automatic.state not in {AutomaticTestState.IDLE, AutomaticTestState.COMPLETED}
                or self.active_current_a != current_a
            ):
                return
            try:
                with self._lock:
                    if timer_generation != self._manual_voltage_timer_generation:
                        return
                    self._set_manual_capture("reading_voltage", "正在读取输出电压", current_a)
                with self._supply_io_lock:
                    if timer_generation != self._manual_voltage_timer_generation:
                        return
                    self._tdk_voltage_burst_stop.set()
                    self._reserve_power_supply_command(wait=True)
                    raw_voltage_v = float(self._require_power_supply().read_output_voltage())
                    self.latest_power_supply_output_voltage_v = raw_voltage_v
                with self._lock:
                    if timer_generation == self._manual_voltage_timer_generation:
                        self._manual_voltage_pending = (time.monotonic(), raw_voltage_v, timer_generation)
                        self._set_manual_capture("validating", "等待读压后的功率确认", current_a)
            except Exception as exc:
                with self._lock:
                    if timer_generation != self._manual_voltage_timer_generation:
                        return
                    self._rollback_manual_stable_power()
                    self._set_manual_capture("failed", f"测试点未暂存：{exc}", current_a)
                self.notify("error", "手动效率记录", str(exc))

        threading.Thread(
            target=read_final_voltage,
            name="manual-voltage",
            daemon=True,
        ).start()

    def _set_manual_capture(
        self, state: str, detail: str, current_a: float | None, *, source: str = "supply",
    ) -> None:
        with self._lock:
            self.manual_capture = {"state": state, "detail": detail, "currentA": current_a, "source": source}
            self._manual_voltage_due_at = None

    def _invalidate_manual_power_capture(self, reason: str = "功率采集已停止，未完成的测试点已取消") -> None:
        """Cancel unfinished point capture without discarding measured history."""
        with self._lock:
            if self.manual_capture["state"] in {"waiting_stable", "waiting_voltage", "reading_voltage", "validating"}:
                self._set_manual_capture("cancelled", reason, self.manual_capture["currentA"])
            self._manual_voltage_timer_generation += 1
            self._rollback_manual_stable_power()
            self.pending_manual_stable_current_a = None
            self.pending_manual_stability_generation = None
            self.recorded_manual_stable_current_a = None
            self.recorded_manual_stability_generation = None

    def _rollback_manual_stable_power(self) -> None:
        """Restore the chart before an unfinished capture. The station lock is held."""
        if self._manual_stable_power_before_capture is None:
            return
        current_a, previous_power_w = self._manual_stable_power_before_capture
        self._manual_stable_power_before_capture = None
        if previous_power_w is None:
            self.stable_power_points.pop(current_a, None)
        else:
            self.stable_power_points[current_a] = previous_power_w
        self.series_revisions["stable"] += 1

    def _recording_configuration(self) -> dict[str, Any]:
        settings = {**self.configuration, "powerMeterRelativeZero": self.power_meter_zero.snapshot()}
        if settings["powerMeterDriverKind"] == "fieldbest":
            # The numeric UI default is not a measured or applied wavelength.
            settings["powerMeterWavelengthNm"] = ""
            settings["powerMeterRelativeZero"] = ""
        return settings

    def _ensure_manual_recording_session(self) -> None:
        tec_temperature = self.backend.tec.snapshot()["testTemperatureC"]
        settings = self._recording_configuration()
        session = self.record_store.current_session
        if (session is not None and session.mode == "manual" and session.ended_at_utc is not None
                and self.record_store.unsaved_records()):
            # Completion is journalled before the file is replaced. Starting a
            # new session now would clear the only pending copy on a failed save.
            raise ValueError("上一批手动测试点尚未保存成功，请先完成保存再记录新点")
        if session is not None and session.mode == "manual" and session.ended_at_utc is None:
            recorded_tec_temperature = (
                session.settings.get("testTemperatureC")
                if session.settings.get("testTemperatureSource") == "tec" else None
            )
            if (
                all(session.settings.get(key) == settings.get(key) for key in MEASUREMENT_CONFIGURATION_KEYS)
                and session.settings.get("powerMeterRelativeZero") == settings["powerMeterRelativeZero"]
                and (settings["powerMeterDriverKind"] != "fieldbest"
                     or session.settings.get("powerMeterResource") == settings["powerMeterResource"])
                and recorded_tec_temperature == tec_temperature
            ):
                return
            if self.record_store.unsaved_records():
                if recorded_tec_temperature != tec_temperature:
                    raise ValueError("TEC 控温条件与未保存测试点不一致，请先保存已有测试点")
                raise ValueError("采集设置与未保存测试点不一致，请先保存已有测试点")
        if tec_temperature is not None:
            settings.update(testTemperatureC=tec_temperature, testTemperatureSource="tec")
        self.record_store.begin_session(
            Path(str(self.configuration["outputDir"])),
            str(self.configuration["sn"]),
            datetime.now(),
            test_station=str(self.configuration["station"]),
            mode="manual",
            product_model=str(self.configuration.get("productModel", "")),
            batch=str(self.configuration.get("batch", "")),
            settings=settings,
            devices=self._device_snapshots(),
        )

    def _record_manual_voltage_point(self, raw_voltage_v: float, *, timer_generation: int | None = None) -> None:
        # A power failure may arrive after the delayed voltage read began.
        # Validate and commit under the same lock as manual capture invalidation.
        with self._lock:
            if timer_generation is not None and timer_generation != self._manual_voltage_timer_generation:
                return
            reader = self.power_meter_reader
            received_at = self.latest_power_received_monotonic_s
            live_limit_s = max(1.0, float(self.configuration["powerMeterIntervalMs"]) * 3.0 / 1_000.0)
            if (
                reader is None
                or not reader.is_ready
                or self._expected_power_meter_stop
                or received_at is None
                or time.monotonic() - received_at > live_limit_s
            ):
                if self.recorded_manual_stable_current_a is not None:
                    self._invalidate_manual_power_capture("功率数据不可用或已过期，本次测试点已取消")
                return
            self._record_manual_voltage_point_locked(raw_voltage_v)

    def _record_manual_voltage_point_locked(self, raw_voltage_v: float) -> None:
        current_a = self.recorded_manual_stable_current_a
        generation = self.recorded_manual_stability_generation
        reading = self.latest_power
        if (
            current_a is None
            or generation is None
            or reading is None
            or current_a <= 0.0
            or current_a != self.active_current_a
            or reading.stability_generation != generation
            or not reading.stable
        ):
            return
        power_w = self._stable_power_w(reading)
        voltage_v = (
            compensate_tdk_output_voltage(raw_voltage_v, current_a)
            if self.power_supply_kind == "tdk"
            else raw_voltage_v
        )
        if not math.isfinite(voltage_v) or voltage_v <= 0.0:
            raise RuntimeError("输出电压无效，未记录效率点")
        self._queue_manual_point(current_a, power_w, reading, self.latest_spectrum, voltage_v, raw_voltage_v)

    def _queue_manual_point(
        self, current_a: float, power_w: float, stable_reading: PowerMeterReading | None,
        frame: SpectrumFrame | None, voltage_v: float, raw_voltage_v: float,
    ) -> None:
        source = "panel" if stable_reading is None else "supply"
        self._set_manual_capture("validating", "正在校验光谱并暂存测试点", current_a, source=source)
        try:
            self._validate_automatic_spectrum(frame)
        except _AutomaticPointQualityError as exc:
            if source == "supply":
                self._rollback_manual_stable_power()
            self._set_manual_capture("failed", f"测试点未暂存：{exc}", current_a, source=source)
            self.notify("warning", "手动测试点未记录", str(exc))
            return
        efficiency = power_w / current_a / voltage_v
        stats = None if frame is None else frame.stats
        self._ensure_manual_recording_session()
        stability = {} if stable_reading is None else {
            "stable_window_s": stable_reading.stable_window_s,
        }
        self.record_store.queue(
            ExcelTestRecord(
                current_a=current_a,
                voltage_v=voltage_v,
                power_w=power_w,
                efficiency=efficiency,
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
                current_source="面板手录" if source == "panel" else "",
            ),
            actual_current_a=current_a,
            voltage_raw_v=raw_voltage_v,
            integration_time_us=(frame.integration_time_us if frame and frame.integration_time_us
                                 else int(self.configuration["integrationTimeUs"])),
            **stability,
        )
        with self._lock:
            self.stable_power_points[current_a] = power_w
            if source == "supply":
                self._manual_stable_power_before_capture = None
            if math.isfinite(efficiency):
                self.efficiency_points[current_a] = efficiency * 100.0
            else:
                self.efficiency_points.pop(current_a, None)
            self.series_revisions["stable"] += 1
        self.export_status = "recording"
        self._set_manual_capture("recorded", f"已暂存 {current_a:g} A 测试点，可保存", current_a, source=source)
        self.notify("info", "手动测试点", f"已暂存 {current_a:g} A 测试点，可保存 Excel")

    def save_manual_records(self) -> dict[str, Any]:
        if not self._manual_save_lock.acquire(blocking=False):
            raise ValueError("手动测试记录正在保存，请勿重复操作")
        try:
            return self._save_manual_records_once()
        finally:
            self._manual_save_lock.release()

    def _save_manual_records_once(self) -> dict[str, Any]:
        session = self.record_store.current_session
        if session is None or session.mode != "manual" or not self.record_store.unsaved_records():
            raise ValueError("没有尚未保存的手动测试点")
        sn = str(self.configuration.get("sn", "")).strip()
        test_station = str(self.configuration.get("station", "")).strip()
        output_dir = str(self.configuration.get("outputDir", "")).strip()
        if not sn:
            raise ValueError("请填写产品 SN")
        if not test_station:
            raise ValueError("请填写测试站别")
        if not output_dir:
            raise ValueError("请选择测试数据输出目录")
        settings = {
            **self.configuration,
            **{key: session.settings[key] for key in MEASUREMENT_CONFIGURATION_KEYS if key in session.settings},
            "powerMeterRelativeZero": session.settings.get("powerMeterRelativeZero"),
        }
        if session.settings.get("testTemperatureSource") == "tec":
            settings.update(testTemperatureC=session.settings["testTemperatureC"], testTemperatureSource="tec")
        self.record_store.retarget_manual_session(
            Path(output_dir),
            sn,
            test_station,
            settings=settings,
        )
        # A failed materialization leaves a durable completion and pending
        # records. Retry the file, not the journal and database ingestion.
        if not (self.export_status == "failed" and session.status == SessionStatus.COMPLETED
                and session.ended_at_utc and session == self.record_store.current_session):
            self.record_store.complete_session(
                SessionStatus.COMPLETED,
                "手动单点保存完成",
                shutdown_confirmed=None,
            )
        self.export_status = "exporting"
        try:
            saved_path = self._save_record_store()
            if saved_path is None:
                raise RuntimeError("Excel 保存未返回目标路径")
        except Exception as exc:
            self.export_status = "failed"
            self.export_error = str(exc)
            raise
        with self._lock:
            current = self.record_store.current_session
            if current is not None and current.session_id == session.session_id:
                self.stable_power_points.clear()
                self.efficiency_points.clear()
                self.series_revisions["stable"] += 1
                if self._manual_stable_power_before_capture is None:
                    self.recorded_manual_stable_current_a = None
                    self.recorded_manual_stability_generation = None
                else:
                    # A pending voltage read may finish, but rollback must not restore saved data.
                    self._manual_stable_power_before_capture = (self._manual_stable_power_before_capture[0], None)
                self.export_status = "completed"
                self.export_error = ""
                self.export_path = str(saved_path)
        self.notify("info", "导出完成", f"手动测试记录已保存：{saved_path}")
        return {"outputPath": str(saved_path)}

    def _on_power_ready(self) -> None:
        reader = self.power_meter_reader
        option = reader.recovered_option if reader is not None else None
        if option is not None:
            with self._lock:
                previous_resource = self.configuration["powerMeterResource"]
                if self.power_meter_reader is not reader or previous_resource != reader.settings.resource:
                    raise RuntimeError("查找期间功率计选择已变化，请重新开始采集")
                old_rows = self.backend.aliases.scans.get("powerMeter", [])
                self.backend.aliases.recovered_meter(option)
                self.configuration["powerMeterResource"] = option.resource
                try:
                    self.backend._persist_configuration()
                except Exception:
                    self.backend.aliases.scans["powerMeter"] = old_rows
                    self.configuration["powerMeterResource"] = previous_resource
                    raise
                with self.backend._lock:
                    self.backend.power_meter_options = [
                        item for item in self.backend.power_meter_options
                        if item.resource not in {previous_resource, option.resource}
                    ] + [option]
                _LOGGER.info("按探头 SN 更新功率计串口 | %s -> %s", previous_resource, option.resource)
        self.automatic.mark_power_meter_ready()

    def _on_power_failed(self, message: str) -> None:
        with self._lock:
            self.power_stable_started_elapsed_s = None
            self.power_stable_elapsed_s = None
        self._invalidate_manual_power_capture()
        self.power_meter_error = str(message)
        self.notify("error", "功率计", message)
        if self.automatic.state not in {AutomaticTestState.IDLE, AutomaticTestState.COMPLETED}:
            self.automatic.power_meter_ready = False
            if self._aging_test_selected():
                reason = f"{self._aging_label()}功率采集失败：{message}"
                self.automatic_terminal_reason = reason
                self._automatic_stop.set()
                self._automatic_resume.set()
                return
            self._request_automatic_point_retry(
                AttemptValidity.DEVICE_ERROR,
                f"功率计错误：{message}",
                pause_kind="power_meter_disconnected",
            )

    def _on_power_finished(self) -> None:
        with self._lock:
            self.power_stable_started_elapsed_s = None
            self.power_stable_elapsed_s = None
        self._invalidate_manual_power_capture()
        self.power_meter_reader = None
        self.automatic.power_meter_ready = False
        if self._expected_power_meter_stop:
            return
        if self._aging_test_selected() and self.automatic.state not in {
            AutomaticTestState.IDLE,
            AutomaticTestState.COMPLETED,
        }:
            self.automatic_terminal_reason = f"{self._aging_label()}功率采集已停止"
            self._automatic_stop.set()
            self._automatic_resume.set()
            return
        if not self._aging_test_selected():
            self._request_automatic_point_retry(
                AttemptValidity.DEVICE_ERROR,
                "功率计采集已停止",
                pause_kind="power_meter_disconnected",
            )

    def set_relative_zero(self, params: dict[str, Any]) -> None:
        with self._lock:
            self._set_relative_zero_locked(params)

    def _set_relative_zero_locked(self, params: dict[str, Any]) -> None:
        if self.power_meter_reader is not None:
            raise RuntimeError("请先停止功率采集，再切换相对调零")
        resource = str(self.configuration.get("powerMeterResource", "")).strip()
        if not resource:
            raise ValueError("请先选择功率计资源")
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是 JSON 布尔值")
        driver_kind = str(self.configuration.get("powerMeterDriverKind", "caihuang")).lower()
        if driver_kind == "ophir":
            raise RuntimeError("Ophir 不支持当前的相对调零指令")
        if driver_kind == "fieldbest":
            raise RuntimeError("请在 FieldBest 表头上调零")
        binding = self.backend.aliases.check("powerMeter", self.configuration)
        if driver_kind == "laserpoint":
            self.power_meter_zero.set_enabled(enabled)
            return
        if driver_kind == "gentec" and self.record_store.unsaved_records():
            raise ValueError("请先保存已有测试点，再切换相对调零")
        from tools.power_meter_mvp import CaihuangPowerMeter, CoherentPowerMeter, GentecPowerMeter

        meter_class = {
            "coherent": CoherentPowerMeter,
            "gentec": GentecPowerMeter,
        }.get(driver_kind, CaihuangPowerMeter)
        meter = meter_class(resource)
        try:
            if driver_kind == "gentec" or (binding and binding.serial):
                reply = meter.test()
                if reply != "OK":
                    raise RuntimeError(f"功率计自检未返回 OK：{reply}")
                expected_serial = _normalize_device_serial(self.configuration.get("powerMeterSerialNumber"))
                if _normalize_device_serial(meter.probe_serial_number) != expected_serial:
                    label = "Gentec-EO 功率计" if driver_kind == "gentec" else "功率计"
                    raise RuntimeError(f"{label}探头序列号与配置不一致，请重新识别")
            meter.set_relative_zero(enabled)
        finally:
            meter.close()
        state = "已启用" if enabled else "已停用"
        self.notify("info", "相对调零", f"功率计相对调零{state}")

    def start_spectrometer(self) -> None:
        with self._lock:
            if self.spectrometer_reader is not None:
                return
            device_id = self.configuration.get("spectrometerDeviceId")
            device_id_val = None if device_id in {None, ""} else int(device_id)
            if device_id_val is None:
                raise ValueError("请先选择光谱仪设备")
            # Automatic testing starts exposure adjustment after the test point's power is stable.
            continuous_auto_integration = (
                self.workflow_access.owner != "automatic"
                and self.manual_controls_allowed()
                and bool(self.configuration["autoIntegration"])
            )
            settings = SpectrometerSettings(
                integration_time_us=int(self.configuration["integrationTimeUs"]),
                interval_ms=int(self.configuration["spectrometerIntervalMs"]),
                device_id=device_id_val,
                auto_integration_enabled=continuous_auto_integration,
                average_frames=int(self.configuration["spectrumAverageFrames"]),
                pib_center_wavelength_nm=float(self.configuration.get("pibCenterWavelengthNm", 976.0)),
                pib_half_range_nm=float(self.configuration.get("pibHalfRangeNm", 1.5)),
                serial_number=str(self.configuration.get("spectrometerSerialNumber", "")),
            )
            reader = SpectrometerReaderThread(settings, headless=True)
            self.spectrometer_reader = reader
            self.spectrometer_error = ""
            self.latest_spectrometer_reading = None
            self.latest_spectrum = None
            self.latest_spectrum_received_monotonic_s = None
            self.latest_spectrum_sampled_at_utc = None
            self.series_revisions["spectrum"] += 1
            reader.reading.connect(self._on_spectrometer_reading)
            reader.ready.connect(self._on_spectrometer_ready)
            reader.failed.connect(self._on_spectrometer_failed)
            reader.status.connect(
                lambda msg: self.backend.set_status(
                    str(msg)
                )
            )
            reader.device_opened.connect(self._on_spectrometer_device_opened)
            reader.integration_time_changed.connect(self._on_integration_changed)
            reader.auto_integration_failed.connect(self._on_auto_integration_failed)
            reader.integration_progress_changed.connect(self._on_integration_progress)
            reader.finished.connect(self._on_spectrometer_finished)
            reader.start()

    def stop_spectrometer(self) -> None:
        reader = self.spectrometer_reader
        if reader is not None:
            self._expected_spectrometer_stop = True
            try:
                reader.stop()
                reader.wait(3_000)
            finally:
                self._expected_spectrometer_stop = False

    def _on_spectrometer_reading(self, reading: SpectrometerReading) -> None:
        reader = self.spectrometer_reader
        frame = reader.take_latest_spectrum() if reader is not None else None
        with self._lock:
            self.latest_spectrometer_reading = reading
            self._update_spectrum_center_lock(reading)
            selecting_point_integration = (
                bool(self.configuration["autoIntegration"])
                and self.automatic.settings is not None
                and self.automatic.settings.use_spectrometer
                and self.automatic.state not in {
                    AutomaticTestState.IDLE, AutomaticTestState.COMPLETED,
                    AutomaticTestState.RAMPING_DOWN,
                }
                and (
                    self._automatic_spectrum_generation is None
                    or frame is None
                    or frame.acquisition_generation != self._automatic_spectrum_generation
                    or not frame.integration_ready
                )
            )
            if selecting_point_integration:
                self.latest_wavelength_stable = False
                self.latest_wavelength_span_nm = math.inf
            else:
                captured_at = reading.captured_monotonic_s
                wavelength_stability = self.wavelength_stability_detector.add_sample(
                    captured_at if math.isfinite(captured_at) else time.monotonic(),
                    reading.centroid_nm,
                )
                self.latest_wavelength_stable = wavelength_stability.stable
                self.latest_wavelength_span_nm = wavelength_stability.span_w
            if frame is not None:
                self.latest_spectrum = frame
                self.latest_spectrum_received_monotonic_s = time.monotonic()
                self.latest_spectrum_sampled_at_utc = datetime.now(timezone.utc).isoformat(
                    timespec="milliseconds"
                )
                self.spectrum_revision += 1
                self.series_revisions["spectrum"] += 1
                saturated = bool(frame.saturation and frame.saturation.saturated)
            else:
                saturated = False
        if (
            saturated
            and not selecting_point_integration
            and self.automatic.settings is not None
            and self.automatic.settings.use_spectrometer
            and self.automatic.state in {
                AutomaticTestState.WAITING_STABLE,
                AutomaticTestState.WAITING_VOLTAGE,
            }
        ):
            reason = "光谱饱和；请缩短积分时间或调整光路后重试当前测试点"
            self._request_automatic_point_retry(
                AttemptValidity.SATURATED,
                reason,
                hold_current=True,
            )
            self.notify(
                "warning",
                "光谱饱和",
                f"{reason}；当前电流保持不变",
                code="spectrum_saturation",
            )

    def _update_spectrum_center_lock(self, reading: SpectrometerReading) -> None:
        locked_center: float | None = None
        lock_reference = ""
        current_lock = self.spectrum_center_locked_nm
        if current_lock is not None:
            peak_nm = float(reading.peak_wavelength_nm)
            if (
                not math.isfinite(peak_nm)
                or abs(peak_nm - current_lock) <= SPECTRUM_CENTER_LOCK_HALF_RANGE_NM
            ):
                self.spectrum_center_candidate_nm = None
                self.spectrum_center_candidate_count = 0
                return
            (
                self.spectrum_center_candidate_nm,
                self.spectrum_center_candidate_count,
            ) = self._advance_spectrum_center_candidate(
                peak_nm,
                self.spectrum_center_candidate_nm,
                self.spectrum_center_candidate_count,
            )
            if self.spectrum_center_candidate_count >= SPECTRUM_CENTER_LOCK_REQUIRED_SAMPLES:
                locked_center = self.spectrum_center_candidate_nm
                lock_reference = "新主峰"
        else:
            (
                self.spectrum_center_candidate_nm,
                self.spectrum_center_candidate_count,
            ) = self._advance_spectrum_center_candidate(
                reading.peak_wavelength_nm,
                self.spectrum_center_candidate_nm,
                self.spectrum_center_candidate_count,
            )
            (
                self.spectrum_centroid_candidate_nm,
                self.spectrum_centroid_candidate_count,
            ) = self._advance_spectrum_center_candidate(
                reading.centroid_nm,
                self.spectrum_centroid_candidate_nm,
                self.spectrum_centroid_candidate_count,
            )
            if self.spectrum_center_candidate_count >= SPECTRUM_CENTER_LOCK_REQUIRED_SAMPLES:
                locked_center = self.spectrum_center_candidate_nm
                lock_reference = "主峰"
            elif self.spectrum_centroid_candidate_count >= SPECTRUM_CENTER_LOCK_REQUIRED_SAMPLES:
                locked_center = self.spectrum_centroid_candidate_nm
                lock_reference = "中心波长"

        if locked_center is None:
            return
        self.spectrum_center_locked_nm = locked_center
        self.spectrum_center_candidate_nm = None
        self.spectrum_center_candidate_count = 0
        self.spectrum_centroid_candidate_nm = None
        self.spectrum_centroid_candidate_count = 0
        self.backend.set_status(
            f"光谱横轴已按{lock_reference}锁定："
            f"{locked_center:.3f} nm ± {SPECTRUM_CENTER_LOCK_HALF_RANGE_NM:g} nm",
        )

    @staticmethod
    def _advance_spectrum_center_candidate(
        raw_center_nm: float,
        candidate_nm: float | None,
        candidate_count: int,
    ) -> tuple[float | None, int]:
        center = float(raw_center_nm)
        if not math.isfinite(center):
            return None, 0
        if candidate_nm is None or abs(center - candidate_nm) > SPECTRUM_CENTER_LOCK_TOLERANCE_NM:
            return center, 1
        next_count = candidate_count + 1
        return candidate_nm + (center - candidate_nm) / next_count, next_count

    def _on_spectrometer_ready(self) -> None:
        self.automatic.mark_spectrum_meter_ready()

    def _on_spectrometer_failed(self, message: str) -> None:
        self.spectrometer_error = str(message)
        self.notify("error", "光谱仪", message)
        if (
            self.automatic.settings is not None
            and self.automatic.settings.use_spectrometer
            and self.automatic.state not in {AutomaticTestState.IDLE, AutomaticTestState.COMPLETED}
        ):
            self.automatic.spectrum_meter_ready = False
            self._request_automatic_point_retry(
                AttemptValidity.DEVICE_ERROR,
                f"光谱仪错误：{message}",
                pause_kind="spectrometer_disconnected",
            )

    def _on_spectrometer_finished(self) -> None:
        self.spectrometer_reader = None
        self.automatic.spectrum_meter_ready = False
        if not self._expected_spectrometer_stop and self.automatic.settings is not None and self.automatic.settings.use_spectrometer:
            self._request_automatic_point_retry(
                AttemptValidity.DEVICE_ERROR,
                "光谱仪采集已停止",
                pause_kind="spectrometer_disconnected",
            )

    def _on_spectrometer_device_opened(self, device_id: int) -> None:
        actual_device_id = int(device_id)
        resource = next(
            (
                item
                for item in self.backend.spectrometer_resources
                if int(item.get("deviceId", -1)) == actual_device_id
            ),
            None,
        )
        serial_number = _normalize_device_serial(
            None if resource is None else resource.get("serialNumber")
        ) or _normalize_device_serial(self.configuration.get("spectrometerSerialNumber"))
        with self._lock:
            previous_value = self.configuration.get("spectrometerDeviceId")
            previous_device_id = (
                None if previous_value in {None, ""} else int(previous_value)
            )
            label = _spectrometer_label(actual_device_id, serial_number)
            self.configuration["spectrometerDeviceId"] = actual_device_id
            self.configuration["spectrometerResource"] = label
            self.configuration["spectrometerSerialNumber"] = serial_number

        with self.backend._lock:
            self.backend.spectrometer_resources = [
                resource
                for resource in self.backend.spectrometer_resources
                if int(resource.get("deviceId", -1)) not in {
                    previous_device_id,
                    actual_device_id,
                }
            ]
            self.backend.spectrometer_resources.append(
                {
                    "label": label,
                    "deviceId": actual_device_id,
                    "serialNumber": serial_number,
                }
            )
        self.backend._persist_configuration()

        if previous_device_id is not None and previous_device_id != actual_device_id:
            # OceanDirect IDs are process-local enumeration handles and may
            # normally change after restarting the SDK or reconnecting USB.
            # A successful automatic rebind needs no operator action, so keep
            # it in the status stream instead of raising a warning toast.
            self.backend.set_status(
                f"光谱仪设备 ID 已从 {previous_device_id} 自动更新为 {actual_device_id}",
                )

    def _on_integration_changed(self, value: int) -> None:
        self.configuration["integrationTimeUs"] = int(value)

    def _on_integration_progress(self, progress: dict[str, Any]) -> None:
        with self._lock:
            if (
                self.automatic.state not in {
                    AutomaticTestState.WAITING_STABLE, AutomaticTestState.WAITING_VOLTAGE,
                }
                or not self.configuration["autoIntegration"]
                or self._automatic_spectrum_generation is None
                or progress["acquisitionGeneration"] != self._automatic_spectrum_generation
            ):
                return
            # Preserve the last tested point through ramp-down/completion; a
            # zero-current live frame must not overwrite its exposure result.
            self._automatic_integration_progress = dict(progress)

    def _on_auto_integration_failed(self, details: dict[str, Any]) -> None:
        generation = int(details.get("acquisition_generation", 0))
        if generation:
            with self._lock:
                if (
                    generation != self._automatic_spectrum_generation
                    or not self.configuration["autoIntegration"]
                    or self.automatic.state not in {
                        AutomaticTestState.WAITING_STABLE,
                        AutomaticTestState.WAITING_VOLTAGE,
                    }
                ):
                    return
                peak = float(details["peak_counts"])
                overexposed = peak > float(details["full_scale_counts"]) * 0.9
                reason = (
                    f"自动积分尝试调整 {int(details['adjustment_count'])} 次后未达到 80%～90% 目标"
                    f"（{int(details['integration_time_us'])} μs，峰值 {peak:g} counts）；"
                    "请检查光路后重试当前点"
                )
                self._request_automatic_point_retry(
                    AttemptValidity.SATURATED if overexposed else AttemptValidity.WEAK_SIGNAL,
                    reason,
                    hold_current=overexposed,
                    pause_kind="spectrum_saturated" if overexposed else "measurement_timeout",
                )
            self.notify("warning", "自动积分未达标", reason, code="spectrum_auto_integration_failed")
            return
        self.notify(
            "warning",
            "自动积分需要处理",
            f"自动积分调整 {int(details['adjustment_count'])} 次后仍未达到目标强度"
            f"（当前 {int(details['integration_time_us'])} μs，峰值 {float(details['peak_counts']):g} counts）。"
            "已暂停自动调整，光谱仍持续采集。请调整光路后停止并重新启动采集，"
            "或关闭自动积分、设置固定积分时间后重新启动采集。",
            code="spectrum_auto_integration_failed",
        )

    def save_spectrum_csv(self, params: dict[str, Any]) -> None:
        frame = self.latest_spectrum
        if frame is None:
            raise ValueError("当前没有可保存的光谱数据")
        requested = str(params.get("path", "")).strip()
        path = (
            Path(requested)
            if requested
            else Path(str(self.configuration["outputDir"])) / f"spectrum_{datetime.now():%Y%m%d_%H%M%S}.csv"
        )
        save_spectrum_curve(path, frame.wavelength, frame.intensity)
        self.notify("info", "光谱保存", f"光谱已保存：{path}")


    def reset_charts(self) -> None:
        with self._lock:
            if (self.automatic.settings and self.automatic.settings.aging_record_times_s
                    and (not self.manual_controls_allowed() or self.export_status == "failed")):
                raise ValueError("请在老化结束并保存记录后清空曲线")
            self.power_points.clear()
            self.stable_power_points.clear()
            self._manual_stable_power_before_capture = None
            self.efficiency_points.clear()
            self.aging_power_points.clear()
            self.aging_archive = None
            self.aging_recorder = None
            self.aging_feedback_at = None
            self.aging_communication_fault = ""
            self.latest_spectrum = None
            self.latest_spectrum_received_monotonic_s = None
            self.latest_spectrum_sampled_at_utc = None
            self.spectrum_center_candidate_nm = None
            self.spectrum_center_candidate_count = 0
            self.spectrum_centroid_candidate_nm = None
            self.spectrum_centroid_candidate_count = 0
            self.spectrum_center_locked_nm = None
            # PD 曲线是独立采集链路；普通图表重置不应让 PD 视图误判为有新数据。
            for key in ("power", "stable", "aging", "spectrum"):
                self.series_revisions[key] += 1

    def stop_all(self) -> None:
        errors: list[str] = []
        try:
            self.end_automatic()
        except Exception as exc:
            errors.append(f"自动测试停止失败：{exc}")
        try:
            self.stop_power_meter()
        except Exception as exc:
            errors.append(f"功率计停止失败：{exc}")
        try:
            self.stop_spectrometer()
        except Exception as exc:
            errors.append(f"光谱仪停止失败：{exc}")
        try:
            self.safe_ramp_down()
        except Exception as exc:
            errors.append(f"安全下电失败：{exc}")
        if errors:
            raise RuntimeError("；".join(errors))

    def _history_records(self, params: dict[str, Any]) -> tuple[Any, ...]:
        from combined_test.test_history import find_test_history

        output = str(params.get("outputDir", self.configuration["outputDir"])).strip()
        sn = str(params.get("sn", self.configuration["sn"])).strip()
        return find_test_history(output, sn) if output and sn else ()

    def _select_latest_test_reference(self, params: dict[str, Any]) -> None:
        records = self._history_records(params)
        self._test_reference = records[0] if records else None

    def build_stable_snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "currentA": current,
                    "powerW": power,
                    "efficiencyPercent": _finite(self.efficiency_points.get(current)),
                }
                for current, power in sorted(self.stable_power_points.items())
            ]

    def build_aging_power_snapshot(self) -> list[dict[str, float]]:
        with self._lock:
            return [dict(point) for point in self.aging_power_points]

    def build_spectrum_snapshot(
        self,
        *,
        allow_cached_grid: bool,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        with self._lock:
            frame = self.latest_spectrum
            wavelength = [] if frame is None else [float(v) for v in frame.wavelength]
            intensity = [] if frame is None else [float(v) for v in frame.intensity]
            # A workflow switch clears the WebView's cached measurements,
            # even when the same instrument keeps the same wavelength axis.
            owner = self.workflow_access.owner
            grid_changed = owner != self._last_spectrum_owner or wavelength != self._last_spectrum_grid
            if grid_changed:
                self._last_spectrum_owner = owner
                self._last_spectrum_grid = wavelength
                self.spectrum_grid_revision += 1

            spectrum: dict[str, Any] = {
                "gridRevision": self.spectrum_grid_revision,
                "intensity": intensity,
            }
            if not allow_cached_grid or grid_changed or len(wavelength) != len(intensity):
                spectrum["wavelengthNm"] = wavelength
            peaks = [
                {
                    "label": item.label,
                    "peakWavelengthNm": _finite(item.peak_wavelength_nm),
                    "peakIntensity": _finite(item.peak_intensity),
                }
                for item in (() if frame is None else frame.peak_annotations)
            ]
            return spectrum, peaks
