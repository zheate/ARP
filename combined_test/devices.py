"""Hardware adapters and acquisition threads for the combined test app."""

from __future__ import annotations

import importlib.util
import math
import os
import re
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from .runtime_logging import get_runtime_logger


_LOGGER = get_runtime_logger("devices")

from .concurrency import Signal, WorkerThread

from tools.visa_session import visa_resource_manager

from .core import PowerStabilityDetector, decode_i2c_value
from .models import (
    PowerMeterOption,
    PowerMeterReading,
    PowerMeterSettings,
    SpectrumFrame,
    SpectrumSaturationResult,
    SpectrometerReading,
    SpectrometerSettings,
)
from .spectrum import (
    SPECTRUM_CENTER_LOCK_REQUIRED_SAMPLES,
    SPECTRUM_CENTER_LOCK_TOLERANCE_NM,
    detect_spectrum_saturation,
    find_spectrum_peak_annotations,
)
from .spectrum_math import calculate_pib_and_smsr, calculate_smsr


POWER_METER_RECONNECT_ATTEMPTS = 3
POWER_METER_RECONNECT_DELAY_S = 0.5
VISA_SYSTEM_ERROR_CODE = -1073807360
VISA_RESOURCE_NOT_FOUND_CODE = -1073807343
VISA_TIMEOUT_CODE = -1073807339


REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_ROOT = REPO_ROOT / "tools"
POWER_METER_PROBE_TIMEOUT_MS = 250
POWER_METER_SCAN_WORKERS = 5
AUTO_INTEGRATION_LOW_FRACTION = 0.8
AUTO_INTEGRATION_HIGH_FRACTION = 0.9
AUTO_INTEGRATION_MAX_COUNTS = 64_000.0
AUTO_INTEGRATION_MIN_US = 3_800
AUTO_INTEGRATION_MAX_US = 300_000
AUTO_INTEGRATION_MAX_ADJUSTMENTS = 10


class SpectrumFrameAverager:
    """Return a rolling mean only after a complete group of compatible frames."""

    def __init__(self, frame_count: int) -> None:
        self.frame_count = max(1, int(frame_count))
        self.reset()

    def reset(self) -> None:
        self._wavelength: list[float] | None = None
        self._frames: deque[list[float]] = deque()
        self._sums: list[float] = []
        self._saturations: deque[SpectrumSaturationResult | None] = deque(maxlen=self.frame_count)

    @property
    def source_saturation(self) -> SpectrumSaturationResult | None:
        """Retain clipping evidence until its raw frame leaves the mean."""
        return max(
            (result for result in self._saturations if result is not None and result.saturated),
            key=lambda result: (result.consecutive_pixels, result.peak_intensity),
            default=None,
        )

    def add(
        self,
        wavelength: Any,
        intensity: Any,
        *,
        saturation: SpectrumSaturationResult | None = None,
    ) -> tuple[list[float], list[float]] | None:
        wavelength_values = [float(value) for value in wavelength]
        intensity_values = [float(value) for value in intensity]
        if not wavelength_values or len(wavelength_values) != len(intensity_values):
            self.reset()
            return None

        if self._wavelength != wavelength_values:
            self.reset()
            self._wavelength = wavelength_values
            self._sums = [0.0] * len(intensity_values)

        if len(self._frames) == self.frame_count:
            oldest = self._frames.popleft()
            for index, value in enumerate(oldest):
                self._sums[index] -= value

        self._frames.append(intensity_values)
        self._saturations.append(saturation)
        for index, value in enumerate(intensity_values):
            self._sums[index] += value

        if len(self._frames) < self.frame_count:
            return None
        divisor = float(len(self._frames))
        return list(self._wavelength), [value / divisor for value in self._sums]


class AutoIntegrationSearch:
    """Binary-search integration time using the established test thresholds."""

    def __init__(self, minimum_us: int, maximum_us: int, full_scale_counts: float) -> None:
        device_minimum_us = max(1, int(minimum_us))
        device_maximum_us = max(device_minimum_us, int(maximum_us))
        self.minimum_us = min(device_maximum_us, max(AUTO_INTEGRATION_MIN_US, device_minimum_us))
        self.maximum_us = max(
            self.minimum_us,
            min(AUTO_INTEGRATION_MAX_US, device_maximum_us),
        )
        self.full_scale_counts = float(full_scale_counts)
        if not math.isfinite(self.full_scale_counts) or self.full_scale_counts <= 0.0:
            self.full_scale_counts = AUTO_INTEGRATION_MAX_COUNTS
        self.reset()

    def reset(self) -> None:
        self.lower_integration_us = self.minimum_us
        self.upper_integration_us = self.maximum_us
        self.adjustment_count = 0

    @property
    def lower_peak_counts(self) -> float:
        return self.full_scale_counts * AUTO_INTEGRATION_LOW_FRACTION

    @property
    def upper_peak_counts(self) -> float:
        return self.full_scale_counts * AUTO_INTEGRATION_HIGH_FRACTION

    def evaluate(self, current_us: int, peak_counts: float) -> tuple[int, bool, bool]:
        """Return ``(next_us, in_range, adjustment_failed)`` for one frame."""
        current = max(self.minimum_us, min(self.maximum_us, int(current_us)))
        peak = float(peak_counts)
        if self.lower_peak_counts <= peak <= self.upper_peak_counts:
            self.reset()
            return current, True, False
        if self.adjustment_count >= AUTO_INTEGRATION_MAX_ADJUSTMENTS:
            return current, False, True

        if peak > self.upper_peak_counts:
            self.upper_integration_us = min(self.upper_integration_us, current)
            next_us = int((current + self.lower_integration_us) / 2.0)
        else:
            self.lower_integration_us = max(self.lower_integration_us, current)
            next_us = int((current + self.upper_integration_us) / 2.0)
        self.adjustment_count += 1
        next_us = max(self.minimum_us, min(self.maximum_us, next_us))
        return next_us, False, False


def load_legacy_ch341_controller_class() -> type:
    from tools.ch341_i2c_controller import CH341I2CController

    return CH341I2CController


from .ch341_ports import Ch341DeviceDescriptor, get_location_path_from_interface_path


def scan_ch341_devices(max_devices: int = 16) -> list[Ch341DeviceDescriptor]:
    """扫描并返回所有在线的 CH341 物理设备描述符列表。"""
    controller_class = load_legacy_ch341_controller_class()
    scanner = getattr(controller_class, "scan_devices", None)
    if not callable(scanner):
        return []
    indices = [int(idx) for idx in scanner(max_devices=max_devices)]
    if not indices:
        return []

    probe = controller_class()
    if not probe.ch341_dll:
        raise RuntimeError("未找到 CH341 DLL 驱动库，请确认驱动已正确安装")

    descriptors: list[Ch341DeviceDescriptor] = []
    for idx in indices:
        iface_path = probe.get_device_interface_path(idx)
        loc_path = get_location_path_from_interface_path(iface_path)
        descriptors.append(
            Ch341DeviceDescriptor(
                device_index=idx,
                interface_path=iface_path,
                location_path=loc_path,
            )
        )
    return descriptors


def create_ch341_controller(device_index: int = 0) -> Any:
    """创建指定 device_index 的独立 CH341 控制器实例。"""
    controller_class = load_legacy_ch341_controller_class()
    return controller_class(device_index=int(device_index))


def parse_i2c_address(text: str) -> int:
    value = text.strip()
    if value.lower().startswith("0x"):
        value = value[2:]
    if not value:
        raise ValueError("I2C 地址不能为空")
    address = int(value, 16)
    if address < 0 or address > 0x7F:
        raise ValueError("I2C 地址必须在 0x00 至 0x7F 范围内")
    return address


def _remove_module_tree(prefix: str) -> None:
    for name in list(sys.modules):
        if name == prefix or name.startswith(f"{prefix}."):
            sys.modules.pop(name, None)


@lru_cache(maxsize=1)
def _load_spectrometer_components_once() -> tuple[type, Any]:
    """Load the local OceanDirect wrapper once instead of on every detect/start."""
    module_name = "_combined_local_spectrometer_mvp"
    _remove_module_tree("application")
    sys.modules.pop(module_name, None)

    module_path = TOOLS_ROOT / "spectrometer_mvp.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载光谱仪模块：{module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module.OceanSpectrometer, module.calculate_stats


def load_spectrometer_components(_root: Path | str | None) -> tuple[type, Any]:
    try:
        return _load_spectrometer_components_once()
    finally:
        # OceanDirect resolves its DLL relative to the process working directory.
        os.chdir(REPO_ROOT)


def normalize_power_resource_name(name: str) -> str:
    value = name.strip().upper()
    if value.startswith("COM") and value[3:].isdigit():
        return f"ASRL{value[3:]}::INSTR"
    return value


def extract_power_resource_name(value: str) -> str:
    """Return the VISA resource from either a raw resource or a UI display label."""
    normalized = normalize_power_resource_name(value)
    ophir_match = re.search(r"\bOPHIR::USB::[^|\s]+", normalized)
    if ophir_match is not None:
        return ophir_match.group(0)
    serial_match = re.search(r"\bASRL\d+::INSTR\b", normalized)
    return serial_match.group(0) if serial_match is not None else normalized


def open_spectrometer_device(
    spectrometer: Any,
    selected_device_id: int | None,
    selected_serial_number: str = "",
) -> int:
    expected_serial = str(selected_serial_number).strip().upper()
    if selected_device_id is None:
        if not expected_serial:
            return int(spectrometer.open_first())

    spectrometer.control.find_usb_devices()
    device_ids = [int(item) for item in spectrometer.control.get_device_ids()]
    if not device_ids:
        raise RuntimeError(
            "OceanDirect 未检测到光谱仪。请确认设备已连接、未被其他程序占用，"
            "然后重新插拔 USB 后重试。"
        )

    if expected_serial:
        matching_ids = [
            device_id
            for device_id in device_ids
            if str(spectrometer.control.get_serial_number(device_id)).strip().upper()
            == expected_serial
        ]
        if len(matching_ids) != 1:
            if not matching_ids:
                raise RuntimeError(
                    f"未找到已记住的光谱仪 SN {expected_serial}，请重新识别光谱仪"
                )
            raise RuntimeError(
                f"光谱仪 SN {expected_serial} 对应多个设备，无法安全选择"
            )
        selected_device_id = matching_ids[0]

    if int(selected_device_id) not in device_ids:
        if len(device_ids) != 1:
            raise RuntimeError(
                f"未找到指定的光谱仪设备 ID {selected_device_id}，当前在线设备: {device_ids}"
            )
        # OceanDirect IDs are enumeration handles rather than persistent USB
        # identities. After a close/reopen or USB reset the same single device
        # may receive another ID, so safely rebind when the choice is
        # unambiguous. Multiple online devices still require explicit choice.
        device_id = device_ids[0]
    else:
        device_id = int(selected_device_id)
    spectrometer.control.open_device(device_id)
    spectrometer.device_id = device_id
    return int(device_id)


def read_power_status_value(ch341_controller: Any, i2c_address: int, command: list[int]) -> float:
    success, result = ch341_controller.i2c_write_read(i2c_address, command, 4)
    if not success:
        raw_command = " ".join(f"{item:02X}" for item in command)
        raise RuntimeError(f"I2C 命令 {raw_command} 读取失败：{result}")
    if command[1] == 0x8C and (len(result) != 4 or list(result[:2]) != [0x5A, 0x28] or result[3] > 99):
        raise RuntimeError(f"LPOWER 输出电流回读帧无效：{result}")
    return decode_i2c_value(result)


def _list_power_meter_serial_resources() -> list[str]:
    with visa_resource_manager() as manager:
        # A default NI-VISA scan can wait for unrelated interfaces on cold start.
        resources = manager.list_resources("ASRL?*::INSTR")
    return sorted({
        resource for item in resources
        if (resource := normalize_power_resource_name(str(item))).startswith("ASRL")
    })


def _serial_power_meter_option(result: Any) -> PowerMeterOption:
    serial_number = str(getattr(result, "serial_number", "")).strip().upper()
    detail = result.detail
    if not serial_number and result.driver_kind == "fieldbest":
        detail = f"{detail} | 无探头 SN"
    elif not serial_number:
        detail = f"{detail} | 未读取到硬件 SN（无法按设备记忆增益）"
    return PowerMeterOption(
        resource=result.resource,
        device_type=result.device_type,
        detail=detail,
        driver_kind=result.driver_kind,
        serial_number=serial_number,
    )


class PowerMeterDetectThread(WorkerThread):
    detected = Signal(object)
    status = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        preferred_resource: str = "",
        parent: object | None = None,
        *,
        scan_all_resources: bool = True,
    ) -> None:
        super().__init__(parent)
        self.excluded_resources: tuple[str, ...] = ()
        self.preferred_resource = preferred_resource
        self.scan_all_resources = scan_all_resources
        self._stop_requested = threading.Event()

    def stop(self) -> None:
        self._stop_requested.set()

    def run(self) -> None:
        scan_started = time.perf_counter()
        try:
            try:
                import pyvisa
                power_meter_mvp = importlib.import_module("tools.power_meter_mvp")

                CaihuangPowerMeter = power_meter_mvp.CaihuangPowerMeter
                CoherentPowerMeter = getattr(power_meter_mvp, "CoherentPowerMeter", None)
                LaserPointPowerMeter = power_meter_mvp.LaserPointPowerMeter
                GentecPowerMeter = getattr(power_meter_mvp, "GentecPowerMeter", None)
                FieldBestPowerMeter = getattr(power_meter_mvp, "FieldBestPowerMeter", None)
                OphirPowerMeter = getattr(power_meter_mvp, "OphirPowerMeter", None)
            except ModuleNotFoundError as exc:
                raise RuntimeError(f"缺少功率计依赖：{exc.name}。请在 sth_eb314 环境中运行。") from exc

            enumeration_started = time.perf_counter()
            resources: list[str] = []
            if self.scan_all_resources:
                try:
                    resources = _list_power_meter_serial_resources()
                except Exception:
                    # Ophir discovery uses an independent USB/COM API.
                    _LOGGER.warning("VISA 资源扫描失败，继续扫描 Ophir USB 设备", exc_info=True)
            enumeration_ms = (time.perf_counter() - enumeration_started) * 1000

            candidates: list[str] = []
            preferred = normalize_power_resource_name(self.preferred_resource)
            if preferred and not preferred.startswith("OPHIR::USB::"):
                candidates.append(preferred)
            if self.scan_all_resources:
                for resource in resources:
                    if resource not in candidates and normalize_power_resource_name(resource) not in self.excluded_resources:
                        candidates.append(resource)

            self.status.emit(f"已发现 {len(candidates)} 个串口，准备识别功率计")
            if len(candidates) == 1:
                self.status.emit(
                    f"正在检测串口 1/1：{candidates[0]}（依次尝试 彩煌、Coherent、LaserPoint、Gentec-EO、FieldBest）"
                )
            elif candidates:
                self.status.emit(f"正在检测串口（0/{len(candidates)}）")

            serial_meter_classes = tuple(
                meter_class
                for meter_class in (CaihuangPowerMeter, CoherentPowerMeter, LaserPointPowerMeter, GentecPowerMeter, FieldBestPowerMeter)
                if meter_class is not None
            )

            def scan_port(resource: str) -> PowerMeterOption | None:
                started = time.perf_counter()
                try:
                    for meter_class in serial_meter_classes:
                        if self._stop_requested.is_set():
                            return None
                        result = meter_class.probe(
                            resource, timeout_ms=POWER_METER_PROBE_TIMEOUT_MS, raise_open_error=True,
                        )
                        if result is not None:
                            return _serial_power_meter_option(result)
                except (pyvisa.errors.VisaIOError, OSError) as exc:
                    _LOGGER.info("功率计识别无法打开串口 | resource=%s | error=%s", resource, exc)
                finally:
                    _LOGGER.info(
                        "功率计串口识别耗时 | resource=%s | elapsed_ms=%.1f",
                        resource, (time.perf_counter() - started) * 1000,
                    )
                return None

            # Ophir exposes a whole-bus probe. Do not disturb another station's session.
            should_scan_ophir = (self.scan_all_resources or preferred.startswith("OPHIR::USB::")) and not any(
                name.startswith("OPHIR::USB::") for name in self.excluded_resources
            )
            probe_ophir = getattr(OphirPowerMeter, "probe_all", None) if should_scan_ophir else None

            def scan_ophir() -> list[PowerMeterOption]:
                if self._stop_requested.is_set():
                    return []
                started = time.perf_counter()
                try:
                    return [
                        PowerMeterOption(
                            resource=result.resource,
                            device_type=result.device_type,
                            detail=result.detail,
                            driver_kind=result.driver_kind,
                            serial_number=str(getattr(result, "serial_number", "")).strip().upper(),
                        )
                        for result in probe_ophir("", timeout_ms=POWER_METER_PROBE_TIMEOUT_MS)
                    ]
                finally:
                    _LOGGER.info("功率计 Ophir USB 识别耗时 | elapsed_ms=%.1f", (time.perf_counter() - started) * 1000)

            serial_options: dict[str, PowerMeterOption] = {}
            usb_options: list[PowerMeterOption] = []
            with ThreadPoolExecutor(
                max_workers=POWER_METER_SCAN_WORKERS,
                thread_name_prefix="power-meter-scan",
            ) as pool:
                usb_future = pool.submit(scan_ophir) if callable(probe_ophir) else None
                pending = {pool.submit(scan_port, resource): resource for resource in candidates}
                for finished_count, future in enumerate(as_completed(pending), start=1):
                    if self._stop_requested.is_set():
                        return
                    option = future.result()
                    if option is not None:
                        serial_options[pending[future]] = option
                    if finished_count < len(pending):
                        self.status.emit(f"正在检测串口（{finished_count}/{len(pending)}）")
                if usb_future is not None and not self._stop_requested.is_set():
                    if not usb_future.done():
                        self.status.emit("串口检测完成，正在扫描 Ophir USB 设备")
                    usb_options = usb_future.result()

            if not self._stop_requested.is_set():
                options = [serial_options[resource] for resource in candidates if resource in serial_options]
                options.extend(usb_options)
                if options:
                    self.status.emit(f"识别完成：发现 {len(options)} 台兼容功率计")
                else:
                    self.status.emit("识别完成：未找到兼容功率计")
                publish_started = time.perf_counter()
                self.detected.emit(options)
                finished = time.perf_counter()
                _LOGGER.info(
                    "功率计识别完成 | serial_enum_ms=%.1f | publish_ms=%.1f | total_ms=%.1f | matches=%d",
                    enumeration_ms, (finished - publish_started) * 1000,
                    (finished - scan_started) * 1000, len(options),
                )
        except Exception as exc:
            _LOGGER.exception("功率计检测线程失败")
            self.failed.emit(str(exc))


class _PowerMeterIdentityError(RuntimeError):
    """The configured port could not be opened or verified as the selected meter."""


class PowerMeterReaderThread(WorkerThread):
    reading = Signal(object)
    status = Signal(str)
    ready = Signal()
    failed = Signal(str)

    def __init__(
        self,
        settings: PowerMeterSettings,
        parent: object | None = None,
        *,
        reserved_serial_resources: tuple[str, ...] = (),
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.recovered_option: PowerMeterOption | None = None
        self._reserved_serial_resources = frozenset(
            normalize_power_resource_name(resource) for resource in reserved_serial_resources
        )
        self._stop_requested = threading.Event()
        self._stability_reset_requested = threading.Event()
        self._stability_state_lock = threading.Lock()
        self._stability_generation = 0
        self._stable_window_s = float(settings.stable_window_s)
        self._stability_limit_percent = float(settings.stability_limit_percent)
        # Historical brand/current-specific limits are ignored in the product.
        self._absolute_floor_w = 0.0
        self._noise_jump_w = float(settings.noise_jump_w)
        self._absolute_span_limit_w: float | None = None
        self.is_ready = False

    def stop(self) -> None:
        self._stop_requested.set()

    def _find_remembered_serial_meter(
        self, meter_class: Any, previous_resource: str, serial_number: str,
    ) -> PowerMeterOption | None:
        matches: list[PowerMeterOption] = []
        for resource in _list_power_meter_serial_resources():
            if self._stop_requested.is_set():
                return None
            if resource == previous_resource or resource in self._reserved_serial_resources:
                continue
            result = meter_class.probe(resource, timeout_ms=POWER_METER_PROBE_TIMEOUT_MS)
            if result is not None:
                option = _serial_power_meter_option(result)
                if option.serial_number == serial_number:
                    matches.append(option)
        if self._stop_requested.is_set():
            return None
        if len(matches) > 1:
            raise RuntimeError(f"探头 SN {serial_number} 对应多个串口，请重新识别并选择功率计")
        return matches[0] if matches else None

    def reset_stability_window(self) -> int:
        """Start a fresh stability window and return its generation number."""
        with self._stability_state_lock:
            self._stability_generation += 1
            generation = self._stability_generation
            self._stability_reset_requested.set()
        return generation

    def update_stability_settings(
        self,
        window_s: float,
        limit_percent: float,
        absolute_span_limit_w: float | None = None,
        *,
        absolute_floor_w: float | None = None,
    ) -> None:
        """Apply stability settings to the active acquisition loop."""
        if absolute_floor_w is not None and (
            not math.isfinite(float(absolute_floor_w)) or absolute_floor_w < 0
        ):
            raise ValueError("功率判稳绝对下限必须是大于或等于 0 W 的有限数值")
        if window_s <= 0:
            raise ValueError("稳定窗口必须大于 0 秒")
        if limit_percent < 0:
            raise ValueError("稳定度限值必须大于或等于 0%")
        if absolute_span_limit_w is not None and (
            not math.isfinite(float(absolute_span_limit_w))
            or float(absolute_span_limit_w) < 0.0
        ):
            raise ValueError("功率峰峰值限值必须大于或等于 0 W")
        with self._stability_state_lock:
            self._stable_window_s = float(window_s)
            self._stability_limit_percent = float(limit_percent)
            self._absolute_floor_w = 0.0
            self._absolute_span_limit_w = None

    def update_noise_jump(self, jump_w: float) -> None:
        if not math.isfinite(jump_w) or jump_w < 0:
            raise ValueError("功率计跳动量必须是非负有限数值")
        with self._stability_state_lock:
            if self._noise_jump_w != float(jump_w):
                self._noise_jump_w = float(jump_w)
                self._stability_generation += 1
                self._stability_reset_requested.set()

    def run(self) -> None:
        meter = None
        active_resource = self.settings.resource
        try:
            try:
                power_meter_mvp = importlib.import_module("tools.power_meter_mvp")

                CaihuangPowerMeter = power_meter_mvp.CaihuangPowerMeter
                CoherentPowerMeter = getattr(power_meter_mvp, "CoherentPowerMeter", None)
                LaserPointPowerMeter = power_meter_mvp.LaserPointPowerMeter
                GentecPowerMeter = getattr(power_meter_mvp, "GentecPowerMeter", None)
                FieldBestPowerMeter = getattr(power_meter_mvp, "FieldBestPowerMeter", None)
                OphirPowerMeter = getattr(power_meter_mvp, "OphirPowerMeter", None)
                normalize_resource = power_meter_mvp.normalize_resource
            except ModuleNotFoundError as exc:
                raise RuntimeError(f"缺少功率计依赖：{exc.name}。请在 sth_eb314 环境中运行。") from exc

            meter_classes = {
                "caihuang": CaihuangPowerMeter,
                "laserpoint": LaserPointPowerMeter,
            }
            if CoherentPowerMeter is not None:
                meter_classes["coherent"] = CoherentPowerMeter
            if GentecPowerMeter is not None:
                meter_classes["gentec"] = GentecPowerMeter
            if FieldBestPowerMeter is not None:
                meter_classes["fieldbest"] = FieldBestPowerMeter
            if OphirPowerMeter is not None:
                meter_classes["ophir"] = OphirPowerMeter
            meter_class = meter_classes.get(self.settings.driver_kind)
            if meter_class is None:
                raise RuntimeError(f"不支持的功率计驱动类型：{self.settings.driver_kind}")

            expected_serial = str(self.settings.serial_number).strip().upper()
            previous_resource = normalize_power_resource_name(active_resource)
            visa_error_type = getattr(
                getattr(getattr(power_meter_mvp, "pyvisa", None), "errors", None),
                "VisaIOError", (),
            )

            def open_configured_meter(resource: str):
                if normalize_power_resource_name(resource) in self._reserved_serial_resources:
                    raise _PowerMeterIdentityError(f"串口 {resource} 正由其他仪器使用")
                candidate = None
                try:
                    try:
                        candidate = meter_class(resource)
                        reply = candidate.test()
                    except visa_error_type as exc:
                        if int(exc.error_code) in {VISA_RESOURCE_NOT_FOUND_CODE, VISA_TIMEOUT_CODE}:
                            raise _PowerMeterIdentityError(str(exc)) from exc
                        raise
                    if reply != "OK":
                        raise _PowerMeterIdentityError(f"功率计自检未返回 OK：{reply}")
                    actual_serial = str(
                        getattr(candidate, "probe_serial_number", "")
                    ).strip().upper()
                    if expected_serial and actual_serial != expected_serial:
                        if not actual_serial:
                            raise _PowerMeterIdentityError(
                                "功率计未返回探头 SN，无法确认是否为已记住的探头；请重新识别功率计"
                            )
                        raise _PowerMeterIdentityError(
                            f"功率计探头已变化：已记住 {expected_serial}，当前 {actual_serial}；"
                            "请重新识别功率计"
                        )
                    if self.settings.driver_kind in {"laserpoint", "coherent"}:
                        candidate.set_power_mode()
                    if self.settings.driver_kind == "laserpoint":
                        candidate.set_gain_mode(3)
                    if self.settings.driver_kind != "fieldbest":
                        candidate.set_wavelength(self.settings.wavelength_nm)
                    return candidate
                except Exception:
                    if candidate is not None:
                        try:
                            candidate.close()
                        except Exception:
                            pass
                    raise

            def is_reconnectable_visa_error(exc: Exception) -> bool:
                return isinstance(exc, visa_error_type) and int(
                    getattr(exc, "error_code", 0)
                ) == VISA_SYSTEM_ERROR_CODE

            recovered_option = None
            try:
                meter = open_configured_meter(active_resource)
            except _PowerMeterIdentityError as exc:
                if not expected_serial or not previous_resource.startswith("ASRL"):
                    raise
                self.status.emit(f"正在按探头 SN {expected_serial} 查找功率计")
                recovered_option = self._find_remembered_serial_meter(
                    meter_class, previous_resource, expected_serial,
                )
                if self._stop_requested.is_set():
                    return
                if recovered_option is None:
                    raise RuntimeError(
                        f"未找到已记住的探头 SN {expected_serial}，请检查连接并重新识别功率计。"
                        f"原串口 {active_resource} 的错误为 {exc}"
                    ) from exc
                active_resource = recovered_option.resource
                meter = open_configured_meter(active_resource)
            if self._stop_requested.is_set():
                return
            self.recovered_option = recovered_option
            meter_name = getattr(meter, "device_type", self.settings.driver_kind)
            self.status.emit(
                f"功率计已连接：{meter_name} | {normalize_resource(active_resource)}"
            )
            self.is_ready = True
            self.ready.emit()

            with self._stability_state_lock:
                stable_window_s = self._stable_window_s
                stability_limit_percent = self._stability_limit_percent
                absolute_span_limit_w = self._absolute_span_limit_w
                absolute_floor_w = self._absolute_floor_w
                noise_jump_w = self._noise_jump_w
            detector = PowerStabilityDetector(
                stable_window_s,
                stability_limit_percent,
                absolute_span_limit_w,
                absolute_floor_w=absolute_floor_w,
                noise_jump_w=noise_jump_w,
            )
            start = time.monotonic()
            connection_generation = 0
            poll_interval_s = self.settings.interval_ms / 1000.0
            next_poll_at = start
            while not self._stop_requested.is_set():
                with self._stability_state_lock:
                    reset_requested = self._stability_reset_requested.is_set()
                    if reset_requested:
                        self._stability_reset_requested.clear()
                    generation = self._stability_generation
                    stable_window_s = self._stable_window_s
                    stability_limit_percent = self._stability_limit_percent
                    absolute_span_limit_w = self._absolute_span_limit_w
                    absolute_floor_w = self._absolute_floor_w
                    noise_jump_w = self._noise_jump_w
                if reset_requested:
                    detector = PowerStabilityDetector(
                        stable_window_s,
                        stability_limit_percent,
                        absolute_span_limit_w,
                        absolute_floor_w=absolute_floor_w,
                        noise_jump_w=noise_jump_w,
                    )
                else:
                    detector.window_s = stable_window_s
                    detector.stability_limit_percent = stability_limit_percent
                    detector.absolute_span_limit_w = absolute_span_limit_w
                    detector.absolute_floor_w = absolute_floor_w
                    detector.noise_jump_w = noise_jump_w
                transaction_started = time.monotonic()
                elapsed = transaction_started - start
                transaction_started_perf_ns = perf_counter_ns()
                try:
                    raw_power_w = meter.read_power_w()
                    zero_offset_w = (
                        self.settings.relative_zero_offset_w
                        if self.settings.driver_kind == "laserpoint" else 0.0
                    )
                    power_w = (raw_power_w - zero_offset_w) * self.settings.software_gain
                except Exception as exc:
                    # Without a probe SN, a reopened port cannot establish continuity.
                    if self.settings.driver_kind == "fieldbest" or not is_reconnectable_visa_error(exc):
                        raise

                    _LOGGER.warning(
                        "功率计 VISA 通信异常，开始自动重连",
                        exc_info=True,
                    )
                    try:
                        meter.close()
                    except Exception:
                        pass
                    meter = None
                    last_error: Exception = exc
                    for attempt in range(1, POWER_METER_RECONNECT_ATTEMPTS + 1):
                        if self._stop_requested.is_set():
                            return
                        if attempt > 1 and self._stop_requested.wait(
                            POWER_METER_RECONNECT_DELAY_S
                        ):
                            return
                        self.status.emit(
                            "功率计通信异常，正在自动重连"
                            f"（{attempt}/{POWER_METER_RECONNECT_ATTEMPTS}）"
                        )
                        try:
                            meter = open_configured_meter(active_resource)
                        except Exception as reconnect_exc:
                            last_error = reconnect_exc
                            continue
                        self.status.emit("功率计自动重连成功，继续采集")
                        connection_generation += 1
                        # A reconnect discards detector history but keeps the active
                        # setpoint token. The next loop rebuilds from current settings.
                        self._stability_reset_requested.set()
                        next_poll_at = time.monotonic()
                        break
                    else:
                        raise RuntimeError(
                            "功率计通信中断，自动重连 "
                            f"{POWER_METER_RECONNECT_ATTEMPTS} 次失败：{last_error}"
                        ) from last_error
                    continue
                if self._stop_requested.is_set():
                    break
                stability = detector.add_sample(elapsed, power_w)
                instrument_token = getattr(meter, "measurement_configuration_token", "")
                if not isinstance(instrument_token, str):
                    instrument_token = ""
                meter_time = (getattr(meter, "last_sample_time_s", None)
                              if self.settings.driver_kind == "ophir" else None)
                self.reading.emit(
                    PowerMeterReading(
                        elapsed_s=elapsed,
                        power_w=power_w,
                        stable=stability.stable,
                        stable_span_w=stability.span_w,
                        stable_window_s=stability.window_s,
                        stable_median_w=stability.median_w,
                        stability_generation=generation,
                        stability_percent=stability.stability_percent,
                        stability_limit_percent=stability_limit_percent,
                        stable_duration_s=stability.stable_duration_s,
                        stability_limit_w=stability.effective_limit_w,
                        stability_drift_w=stability.drift_w,
                        stability_drift_limit_w=stability.drift_limit_w,
                        stability_drift_exceeded=stability.drift_exceeded,
                        stability_two_sigma_w=stability.two_sigma_w,
                        connection_generation=connection_generation,
                        transaction_started_monotonic_s=transaction_started,
                        transaction_started_perf_ns=transaction_started_perf_ns,
                        instrument_configuration_token=instrument_token,
                        raw_power_w=raw_power_w,
                        relative_zero_offset_w=zero_offset_w,
                        meter_time_s=meter_time if isinstance(meter_time, (int, float)) else None,
                    )
                )
                next_poll_at += poll_interval_s
                delay_s = next_poll_at - time.monotonic()
                if delay_s > 0.0:
                    self._stop_requested.wait(delay_s)
                elif delay_s <= -poll_interval_s:
                    # Preserve the cadence after a small timer/read overrun.
                    # Discard a full missed period instead of building backlog.
                    next_poll_at = time.monotonic()
        except Exception as exc:
            _LOGGER.exception(
                "功率计采集线程失败 | driver=%s | resource=%s",
                self.settings.driver_kind, active_resource,
            )
            self.failed.emit(str(exc))
        finally:
            self.is_ready = False
            if meter is not None:
                try:
                    meter.close()
                except Exception:
                    pass


@dataclass(frozen=True)
class TdkReading:
    """Latest TDK MC?/MV? pair captured by the background reader."""

    output_current_a: float
    output_voltage_v: float


class TdkReaderThread(WorkerThread):
    """Poll TDK MC?/MV? in the background so the GUI never blocks on RS-232.

    The serial transaction lock inside :class:`TdkLambdaPowerSupply` keeps
    this loop from interleaving with GUI write commands.
    """

    reading = Signal(object)
    status = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        supply: Any,
        interval_s: float = 1.0,
        parent: object | None = None,
    ) -> None:
        super().__init__(parent)
        self.supply = supply
        self.interval_s = max(0.2, float(interval_s))
        self._stop_requested = threading.Event()
        self._latest_lock = threading.Lock()
        self._latest: TdkReading | None = None
        self.is_ready = False

    def stop(self) -> None:
        self._stop_requested.set()

    def take_latest_reading(self) -> TdkReading | None:
        """Return the newest reading and clear the slot, mailbox style."""
        with self._latest_lock:
            reading = self._latest
            self._latest = None
        return reading

    def run(self) -> None:
        self.is_ready = True
        failure_reported = False
        try:
            while not self._stop_requested.is_set():
                try:
                    current_a = self.supply.read_output_current()
                    voltage_v = self.supply.read_output_voltage()
                except Exception as exc:
                    # Keep polling: the GUI falls back to direct reads while
                    # the cache stays stale. Report the failure only once so
                    # a dead link does not spam the log every second.
                    if not failure_reported:
                        failure_reported = True
                        _LOGGER.exception("TDK 后台读取失败")
                        self.failed.emit(str(exc))
                else:
                    if failure_reported:
                        self.status.emit("TDK 读数已恢复")
                        failure_reported = False
                    reading = TdkReading(
                        output_current_a=float(current_a),
                        output_voltage_v=float(voltage_v),
                    )
                    with self._latest_lock:
                        self._latest = reading
                    self.reading.emit(reading)
                self._stop_requested.wait(self.interval_s)
        finally:
            self.is_ready = False


class SpectrometerReaderThread(WorkerThread):
    reading = Signal(object)
    status = Signal(str)
    ready = Signal()
    failed = Signal(str)
    device_opened = Signal(int)
    integration_time_changed = Signal(int)
    full_scale_changed = Signal(float)
    auto_integration_failed = Signal(object)
    integration_progress_changed = Signal(object)

    def __init__(
        self,
        settings: SpectrometerSettings,
        parent: object | None = None,
        *,
        headless: bool = False,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.headless = bool(headless)
        self._stop_requested = threading.Event()
        self._latest_spectrum_lock = threading.Lock()
        self._latest_spectrum: SpectrumFrame | None = None
        self._auto_integration_enabled = threading.Event()
        if settings.auto_integration_enabled:
            self._auto_integration_enabled.set()
        self._resume_auto_integration_requested = threading.Event()
        self._fixed_integration_lock = threading.Lock()
        self._fixed_integration_time_us: int | None = None
        self._fixed_integration_pending = threading.Event()
        self._point_integration_pending = threading.Event()
        self._requested_point_generation = 0
        self._point_generation = 0
        self._point_integration_ready = True
        self._active_integration_time_us: int | None = None
        self._spectrum_averager = SpectrumFrameAverager(settings.average_frames)
        self._calculate_stats: Any = None
        self._auto_integration_center_nm: float | None = None
        self._auto_integration_center_samples = 0
        self._auto_integration_center_ready = False
        self.full_scale_counts = AUTO_INTEGRATION_MAX_COUNTS
        self.is_ready = False

    def stop(self) -> None:
        self._stop_requested.set()

    def enable_auto_integration(self) -> None:
        self._reset_auto_integration_center_lock()
        self._auto_integration_enabled.set()
        self._resume_auto_integration_requested.set()

    def use_fixed_integration_time(self, integration_time_us: int) -> None:
        """Disable auto integration and apply a fixed time on the reader thread."""
        with self._fixed_integration_lock:
            self._point_integration_pending.clear()
            self._fixed_integration_time_us = int(integration_time_us)
            self._fixed_integration_pending.set()
        self._resume_auto_integration_requested.clear()

    def begin_point_auto_integration(self) -> int:
        """Select exposure once, then publish a fresh fixed-exposure average.

        The returned generation excludes in-flight frames and averages from
        previous setpoints, including retries at the same current.
        """
        with self._fixed_integration_lock:
            self._fixed_integration_pending.clear()
            self._fixed_integration_time_us = None
            self._requested_point_generation += 1
            self._point_integration_pending.set()
            return self._requested_point_generation

    def _take_point_integration_request(self) -> int | None:
        with self._fixed_integration_lock:
            if not self._point_integration_pending.is_set():
                return None
            self._point_integration_pending.clear()
            return self._requested_point_generation

    def _take_fixed_integration_time(self) -> int | None:
        if not self._fixed_integration_pending.is_set():
            return None
        with self._fixed_integration_lock:
            integration_time_us = self._fixed_integration_time_us
            self._fixed_integration_time_us = None
            self._fixed_integration_pending.clear()
        return integration_time_us

    def _reset_auto_integration_center_lock(self) -> None:
        self._auto_integration_center_nm = None
        self._auto_integration_center_samples = 0
        self._auto_integration_center_ready = False

    def _has_stable_auto_integration_center(self, stats: Any) -> bool:
        """Require a real, stable spectrum before increasing integration time."""
        try:
            center_nm = float(stats.peak_wavelength_nm)
        except (AttributeError, TypeError, ValueError):
            center_nm = math.nan
        if not math.isfinite(center_nm):
            self._reset_auto_integration_center_lock()
            return False
        if self._auto_integration_center_ready:
            return True
        candidate_nm = self._auto_integration_center_nm
        if (
            candidate_nm is None
            or abs(center_nm - candidate_nm) > SPECTRUM_CENTER_LOCK_TOLERANCE_NM
        ):
            self._auto_integration_center_nm = center_nm
            self._auto_integration_center_samples = 1
            return False
        next_samples = self._auto_integration_center_samples + 1
        self._auto_integration_center_nm = candidate_nm + (
            center_nm - candidate_nm
        ) / next_samples
        self._auto_integration_center_samples = next_samples
        if next_samples < SPECTRUM_CENTER_LOCK_REQUIRED_SAMPLES:
            return False
        self._auto_integration_center_ready = True
        self.status.emit(
            f"光谱中心已稳定在 {self._auto_integration_center_nm:.3f} nm，开始自动积分"
        )
        return True

    def resume_auto_integration(self) -> None:
        self._resume_auto_integration_requested.set()

    def _report_point_integration(
        self, stage: str, integration_us: int, peak_counts: float, adjustment_count: int,
    ) -> None:
        """Publish paired raw-frame facts even when the search discards a frame."""
        if not self._point_generation:
            return
        self.integration_progress_changed.emit({
            "acquisitionGeneration": self._point_generation,
            "stage": stage,
            "integrationTimeUs": int(integration_us),
            "peakCounts": peak_counts if math.isfinite(peak_counts) else None,
            "fullScaleCounts": self.full_scale_counts,
            "adjustmentCount": int(adjustment_count),
        })

    def take_latest_spectrum(self) -> SpectrumFrame | None:
        """Return the newest frame and discard any older, superseded frame."""
        with self._latest_spectrum_lock:
            spectrum = self._latest_spectrum
            self._latest_spectrum = None
        return spectrum

    def _publish_latest_spectrum(self, frame: SpectrumFrame) -> None:
        # The frontend deliberately polls this one-slot mailbox. A queued callback
        # per frame would retain every pair of arrays when plotting is slower
        # than acquisition and can grow memory without a bound.
        # OceanDirect/native wrappers are allowed to reuse their output buffers.
        # Keep an immutable snapshot so the following acquisition cannot mutate
        # a frame while the GUI or Tauri bridge is still serializing it.
        wavelength_copy = self._copy_spectrum_values(frame.wavelength)
        intensity_copy = self._copy_spectrum_values(frame.intensity)
        with self._latest_spectrum_lock:
            self._latest_spectrum = SpectrumFrame(
                wavelength=wavelength_copy,
                intensity=intensity_copy,
                stats=frame.stats,
                pib=frame.pib,
                smsr=frame.smsr,
                saturation=frame.saturation,
                peak_annotations=frame.peak_annotations,
                peak_intensity=frame.peak_intensity,
                integration_time_us=frame.integration_time_us,
                acquisition_generation=frame.acquisition_generation,
                integration_ready=frame.integration_ready,
            )

    def _publish_averaged_spectrum(
        self,
        wavelength: Any,
        intensity: Any,
        *,
        captured_monotonic_s: float = math.nan,
    ) -> tuple[list[float], list[float]] | None:
        averaged = self._spectrum_averager.add(
            wavelength,
            intensity,
            saturation=detect_spectrum_saturation(intensity, self.full_scale_counts),
        )
        if averaged is not None:
            calculate_stats = self._calculate_stats
            if calculate_stats is None:
                from .spectrum_math import calculate_stats

            self._publish_analyzed_spectrum(
                averaged[0],
                averaged[1],
                calculate_stats(averaged[0], averaged[1]),
                source_saturation=self._spectrum_averager.source_saturation,
                captured_monotonic_s=captured_monotonic_s,
            )
        return averaged

    def _publish_analyzed_spectrum(
        self,
        wavelength: Any,
        intensity: Any,
        stats: Any,
        *,
        source_saturation: SpectrumSaturationResult | None = None,
        captured_monotonic_s: float = math.nan,
    ) -> None:
        """Analyze an averaged frame on the reader thread and publish it.

        Mirrors the GUI-side analysis previously done per frame in
        the frontend spectrum callback: saturation detection, PIB, SMSR and
        peak annotations all run here so the GUI thread only consumes results.
        """
        saturation = detect_spectrum_saturation(intensity, self.full_scale_counts)
        if source_saturation is not None and source_saturation.saturated:
            # Averaging can lower a clipped plateau below full scale, but it
            # cannot recover the signal lost in any contributing raw frame.
            saturation = source_saturation
        try:
            peak_intensity = max(float(value) for value in intensity)
        except (TypeError, ValueError):
            peak_intensity = 0.0
        try:
            has_enough_pib_samples = len(intensity) >= 3
        except TypeError:
            has_enough_pib_samples = True
        pib = math.nan
        smsr = None
        if not saturation.saturated:
            if has_enough_pib_samples:
                pib, smsr = calculate_pib_and_smsr(
                    wavelength, intensity,
                    center_nm=self.settings.pib_center_wavelength_nm,
                    half_range_nm=self.settings.pib_half_range_nm,
                )
            else:
                smsr = calculate_smsr(wavelength, intensity)
        annotations = (
            find_spectrum_peak_annotations(
                zip(wavelength, intensity),
                smsr_result=smsr,
            )
            if smsr is not None
            else []
        )
        self._publish_latest_spectrum(
            SpectrumFrame(
                wavelength=wavelength,
                intensity=intensity,
                stats=stats,
                pib=pib,
                smsr=smsr,
                saturation=saturation,
                peak_annotations=tuple(annotations),
                peak_intensity=float(peak_intensity),
                integration_time_us=self._active_integration_time_us,
                acquisition_generation=self._point_generation,
                integration_ready=self._point_integration_ready,
            )
        )
        self.reading.emit(
            SpectrometerReading(
                peak_wavelength_nm=stats.peak_wavelength_nm,
                centroid_nm=stats.centroid_nm,
                fwhm_nm=stats.fwhm_nm,
                captured_monotonic_s=captured_monotonic_s,
            )
        )

    @staticmethod
    def _copy_spectrum_values(values: Any) -> Any:
        copy_values = getattr(values, "copy", None)
        if callable(copy_values):
            return copy_values()
        try:
            return tuple(values)
        except TypeError:
            return values

    def run(self) -> None:
        spectrometer = None
        try:
            try:
                OceanSpectrometer, calculate_stats = load_spectrometer_components(None)
            except ModuleNotFoundError as exc:
                raise RuntimeError(
                    f"缺少光谱仪依赖：{exc.name}。请检查项目环境和本地 OceanDirect 文件。"
                ) from exc
            self._calculate_stats = calculate_stats

            startup_error: Exception | None = None
            for attempt in range(2):
                try:
                    spectrometer = OceanSpectrometer()
                    device_id = open_spectrometer_device(
                        spectrometer,
                        self.settings.device_id,
                        self.settings.serial_number,
                    )
                    minimum_integration_us = int(
                        getattr(spectrometer, "get_minimum_integration_time", lambda: 1)()
                    )
                    device_maximum_integration_us = max(
                        minimum_integration_us,
                        int(
                            getattr(
                                spectrometer,
                                "get_maximum_integration_time",
                                lambda: 10_000_000,
                            )()
                        ),
                    )
                    maximum_intensity = float(
                        getattr(
                            spectrometer,
                            "get_maximum_intensity",
                            lambda: AUTO_INTEGRATION_MAX_COUNTS,
                        )()
                    )
                    self.full_scale_counts = (
                        maximum_intensity
                        if math.isfinite(maximum_intensity) and maximum_intensity > 0.0
                        else AUTO_INTEGRATION_MAX_COUNTS
                    )
                    integration_search = AutoIntegrationSearch(
                        minimum_integration_us,
                        device_maximum_integration_us,
                        self.full_scale_counts,
                    )
                    requested_fixed_integration_us = self._take_fixed_integration_time()
                    if requested_fixed_integration_us is not None:
                        self._auto_integration_enabled.clear()
                    configured_integration_us = (
                        int(self.settings.integration_time_us)
                        if requested_fixed_integration_us is None
                        else requested_fixed_integration_us
                    )
                    current_integration_us = (
                        integration_search.minimum_us
                        if self._auto_integration_enabled.is_set()
                        else max(
                            minimum_integration_us,
                            min(configured_integration_us, device_maximum_integration_us),
                        )
                    )
                    spectrometer.set_integration_time(current_integration_us)
                    self._active_integration_time_us = current_integration_us
                    self.full_scale_changed.emit(self.full_scale_counts)
                    break
                except Exception as exc:
                    startup_error = exc
                    if spectrometer is not None:
                        try:
                            spectrometer.close()
                        except Exception:
                            pass
                    spectrometer = None
                    if attempt == 0 and not self._stop_requested.is_set():
                        self.status.emit(
                            "光谱仪首次启动失败，正在清理 OceanDirect 会话并自动重试…"
                        )
                        self._stop_requested.wait(0.5)
                        if self._stop_requested.is_set():
                            return
                        continue
                    raise RuntimeError(
                        "OceanDirect 光谱仪启动失败（自动重试后仍失败）："
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
            if startup_error is not None and spectrometer is None:
                raise RuntimeError(
                    "OceanDirect 光谱仪启动失败："
                    f"{type(startup_error).__name__}: {startup_error}"
                ) from startup_error
            if self._stop_requested.is_set():
                return
            self.device_opened.emit(device_id)
            if current_integration_us != self.settings.integration_time_us:
                self.integration_time_changed.emit(current_integration_us)
                self.status.emit(
                    f"光谱仪积分时间已调整到设备允许范围：{current_integration_us} us"
                )
            self.status.emit(f"光谱仪已连接，设备 ID：{device_id}")
            self.status.emit(f"光谱平均：{self._spectrum_averager.frame_count} 帧滚动平均")
            self.is_ready = True
            self.ready.emit()

            auto_integration_waiting_for_operator = False
            while not self._stop_requested.is_set():
                requested_fixed_integration_us = self._take_fixed_integration_time()
                if requested_fixed_integration_us is not None:
                    self._spectrum_averager.reset()
                    self._auto_integration_enabled.clear()
                    self._reset_auto_integration_center_lock()
                    self._point_generation = 0
                    self._point_integration_ready = True
                    with self._latest_spectrum_lock:
                        self._latest_spectrum = None
                    fixed_integration_us = max(
                        minimum_integration_us,
                        min(requested_fixed_integration_us, device_maximum_integration_us),
                    )
                    if fixed_integration_us != current_integration_us:
                        spectrometer.set_integration_time(fixed_integration_us)
                        current_integration_us = fixed_integration_us
                        self._active_integration_time_us = current_integration_us
                        self.integration_time_changed.emit(current_integration_us)
                        self.status.emit(
                            f"光谱仪固定积分时间：{current_integration_us} us"
                        )
                    auto_integration_waiting_for_operator = False
                point_generation = self._take_point_integration_request()
                if point_generation is not None:
                    self._point_generation = point_generation
                    self._point_integration_ready = False
                    self._spectrum_averager.reset()
                    with self._latest_spectrum_lock:
                        self._latest_spectrum = None
                    self._reset_auto_integration_center_lock()
                    self._resume_auto_integration_requested.clear()
                    self._auto_integration_enabled.set()
                    integration_search.reset()
                    auto_integration_waiting_for_operator = False
                    point_integration_us = max(
                        integration_search.minimum_us,
                        min(current_integration_us, integration_search.maximum_us),
                    )
                    if point_integration_us != current_integration_us:
                        spectrometer.set_integration_time(point_integration_us)
                        current_integration_us = point_integration_us
                        self._active_integration_time_us = current_integration_us
                        self.integration_time_changed.emit(current_integration_us)
                wavelength, intensity = spectrometer.read_spectrum()
                captured_monotonic_s = time.monotonic()
                if self._stop_requested.is_set():
                    break
                # A fixed-time request may arrive while the native read is in
                # progress. Do not publish that now-stale frame.
                if self._fixed_integration_pending.is_set() or self._point_integration_pending.is_set():
                    continue
                if self._auto_integration_enabled.is_set():
                    if self._resume_auto_integration_requested.is_set():
                        self._resume_auto_integration_requested.clear()
                        self._spectrum_averager.reset()
                        integration_search.reset()
                        self._reset_auto_integration_center_lock()
                        self._point_generation = 0
                        self._point_integration_ready = True
                        auto_integration_waiting_for_operator = False
                    if auto_integration_waiting_for_operator:
                        self._publish_averaged_spectrum(
                            wavelength, intensity, captured_monotonic_s=captured_monotonic_s,
                        )
                        self._stop_requested.wait(self.settings.interval_ms / 1000.0)
                        continue
                    try:
                        peak_counts = max(value for raw in intensity if math.isfinite(value := float(raw)))
                    except (TypeError, ValueError):
                        peak_counts = 0.0
                    # A clipped/overexposed spectrum cannot supply a reliable
                    # center. Shorten exposure before asking it to stabilize.
                    if peak_counts <= integration_search.upper_peak_counts:
                        stats = self._calculate_stats(wavelength, intensity)
                        if not self._has_stable_auto_integration_center(stats):
                            self._report_point_integration(
                                "waiting_center", current_integration_us, peak_counts,
                                integration_search.adjustment_count,
                            )
                            self._publish_analyzed_spectrum(
                                wavelength, intensity, stats, captured_monotonic_s=captured_monotonic_s,
                            )
                            self._stop_requested.wait(self.settings.interval_ms / 1000.0)
                            continue
                    (
                        adjusted_integration_us,
                        intensity_in_range,
                        adjustment_failed,
                    ) = integration_search.evaluate(current_integration_us, peak_counts)
                    if adjustment_failed:
                        self._report_point_integration(
                            "failed", current_integration_us, peak_counts, integration_search.adjustment_count,
                        )
                        auto_integration_waiting_for_operator = True
                        self._publish_averaged_spectrum(
                            wavelength, intensity, captured_monotonic_s=captured_monotonic_s,
                        )
                        self.auto_integration_failed.emit(
                            {
                                "peak_counts": peak_counts,
                                "full_scale_counts": integration_search.full_scale_counts,
                                "integration_time_us": current_integration_us,
                                "adjustment_count": integration_search.adjustment_count,
                                "acquisition_generation": self._point_generation,
                            }
                        )
                        self._stop_requested.wait(self.settings.interval_ms / 1000.0)
                        continue
                    if not intensity_in_range:
                        self._report_point_integration(
                            "adjusting", current_integration_us, peak_counts, integration_search.adjustment_count,
                        )
                        if adjusted_integration_us != current_integration_us:
                            self._spectrum_averager.reset()
                            with self._latest_spectrum_lock:
                                self._latest_spectrum = None
                            current_integration_us = adjusted_integration_us
                            self._active_integration_time_us = current_integration_us
                            spectrometer.set_integration_time(current_integration_us)
                            self.integration_time_changed.emit(current_integration_us)
                            self.status.emit(f"光谱仪自动积分时间：{current_integration_us} us")
                            # This spectrum belongs to the previous integration
                            # time. Publishing it after the setting changes makes
                            # the UI show a stale saturated plateau under the new
                            # integration value, so deliberately discard it.
                        else:
                            # At a device limit there is no newer setting to wait
                            # for; keep the live spectrum visible so the operator
                            # can adjust the receiver position.
                            self._publish_averaged_spectrum(
                                wavelength, intensity, captured_monotonic_s=captured_monotonic_s,
                            )
                        self._stop_requested.wait(self.settings.interval_ms / 1000.0)
                        continue
                    if self._point_generation:
                        self._report_point_integration(
                            "locked", current_integration_us, peak_counts, integration_search.adjustment_count,
                        )
                        # Freeze this point's exposure. None of the center-lock
                        # or search frames may contribute to its final average.
                        self._auto_integration_enabled.clear()
                        self._point_integration_ready = True
                        self._spectrum_averager.reset()
                        with self._latest_spectrum_lock:
                            self._latest_spectrum = None
                        self.status.emit(f"当前测试点积分时间已固定：{current_integration_us} us")
                        self._stop_requested.wait(self.settings.interval_ms / 1000.0)
                        continue
                elif self._point_generation and self._point_integration_ready:
                    try:
                        peak_counts = max(value for raw in intensity if math.isfinite(value := float(raw)))
                    except (TypeError, ValueError):
                        peak_counts = math.nan
                    self._report_point_integration("locked", current_integration_us, peak_counts, 0)
                self._publish_averaged_spectrum(wavelength, intensity, captured_monotonic_s=captured_monotonic_s)
                self._stop_requested.wait(self.settings.interval_ms / 1000.0)
        except Exception as exc:
            _LOGGER.exception("光谱仪采集线程失败")
            self.failed.emit(
                f"OceanDirect 光谱仪采集失败：{type(exc).__name__}: {exc}"
            )
        finally:
            self.is_ready = False
            if spectrometer is not None:
                try:
                    spectrometer.close()
                except Exception:
                    pass
