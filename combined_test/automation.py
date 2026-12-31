"""Pure planning helpers for automatic current tests."""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum


MAX_CURRENT_CENTIAMPS = 2000
MIN_POWER_SUPPLY_COMMAND_INTERVAL_S = 1.1
ORDINARY_AUTO_POST_STABLE_DELAY_S = 5.0
FINAL_AUTO_POST_STABLE_DELAY_S = 10.0
SERIAL_RAMP_STEP_A = 0.5
SERIAL_RAMP_INTERVAL_S = 0.2
MAX_AUTOMATIC_SEQUENCE_POINTS = 10_000
MAX_CUSTOM_POINT_DWELL_S = 24.0 * 60.0 * 60.0
POWER_DROP_PROTECTION_RELATIVE_FRACTION = 0.30
POWER_DROP_PROTECTION_WINDOW_S = 5.0
POWER_DROP_PROTECTION_CONFIRMATION_SAMPLES = 3


class StableHoldTimer:
    """Confirm stability using new samples and elapsed wall time together."""

    def __init__(self, required_s: float, gap_limit_s: float) -> None:
        self.required_s = required_s
        self.gap_limit_s = gap_limit_s
        self.reset()

    def reset(self) -> None:
        self.elapsed_s = 0.0
        self._credited_s = 0.0
        self._first_sample: float | None = None
        self._started_at: float | None = None
        self._last_sample: float | None = None
        self._last_received: float | None = None

    def freeze(self) -> None:
        """Keep only completed intervals. Resume from a new pair of clocks."""
        self._credited_s = self.elapsed_s
        self._first_sample = self._started_at = None
        self._last_sample = self._last_received = None

    def observe(self, sample_s: float, received_at: float, now: float, *, stable: bool) -> float:
        if not stable or not all(math.isfinite(value) for value in (sample_s, received_at, now)) or not 0 <= now - received_at <= self.gap_limit_s:
            self.reset()
            return 0.0
        if self._last_sample is not None and self._last_received is not None and (
            not 0 <= sample_s - self._last_sample <= self.gap_limit_s
            or not 0 <= received_at - self._last_received <= self.gap_limit_s
        ):
            self.reset()
        if self._first_sample is None or self._started_at is None:
            self._first_sample = sample_s
            self._started_at = now
        elif sample_s == self._last_sample:
            return self.elapsed_s
        self._last_sample = sample_s
        self._last_received = received_at
        segment_s = max(0., min(sample_s - self._first_sample, now - self._started_at))
        self.elapsed_s = min(self.required_s, self._credited_s + segment_s)
        return self.elapsed_s


class AutomaticTestState(str, Enum):
    IDLE = "idle"
    STARTING = "starting"
    SETTING_CURRENT = "setting_current"
    WAITING_STABLE = "waiting_stable"
    WAITING_VOLTAGE = "waiting_voltage"
    SAVING_POINT = "saving_point"
    RAMPING_DOWN = "ramping_down"
    PAUSED = "paused"
    COMPLETED = "completed"


@dataclass(frozen=True)
class AutomaticCurrentPoint:
    current_a: float
    dwell_s: float


@dataclass(frozen=True)
class AgingSchedule:
    """Fixed positive deadlines, including the exact end time."""
    duration_ms: int
    interval_ms: int
    settle_ms: int = 0

    def __post_init__(self) -> None:
        if type(self.settle_ms) is not int or not 0 <= self.settle_ms <= 2**53 - 1:
            raise ValueError("首点稳定时长必须是非负毫秒整数")
        if self.duration_ms <= 0 or self.interval_ms <= 0:
            raise ValueError("老化总时长和记录间隔必须大于 0")
        if self.__len__() > 1_048_575:
            raise ValueError("老化记录超出 Excel 单表行数，请增大记录间隔")

    def __len__(self) -> int:
        return (self.duration_ms + self.interval_ms - 1) // self.interval_ms

    def __getitem__(self, index: int) -> float:
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        return min((index + 1) * self.interval_ms, self.duration_ms) / 1000


@dataclass(frozen=True)
class AutomaticTestSettings:
    initial_current_a: float = 1.0
    target_current_a: float = 20.0
    current_step_a: float = 1.0
    point_timeout_s: float = 120.0
    ramp_down_step_a: float = 5.0
    ramp_down_interval_s: float = MIN_POWER_SUPPLY_COMMAND_INTERVAL_S
    pause_ramp_down_timeout_s: float = 30.0
    use_spectrometer: bool = True
    maximum_current_a: float | None = MAX_CURRENT_CENTIAMPS / 100.0
    current_plan_mode: str = "range"
    custom_current_points: tuple[AutomaticCurrentPoint, ...] = ()
    custom_hold_ramp_enabled: bool = False
    aging_record_times_s: AgingSchedule | tuple[float, ...] = ()


@dataclass(frozen=True)
class PowerDropProtectionResult:
    """Result of checking one automatic-test power sample."""

    triggered: bool
    reference_power_w: float | None
    observed_power_w: float
    drop_w: float = 0.0
    threshold_w: float = 0.0
    confirmation_count: int = 0
    confirmation_required: int = POWER_DROP_PROTECTION_CONFIRMATION_SAMPLES
    confirmation_samples_w: tuple[float, ...] = ()


class PowerDropProtectionDetector:
    """Latch when power falls by more than the limit over a rolling window."""

    def __init__(
        self,
        relative_fraction: float = POWER_DROP_PROTECTION_RELATIVE_FRACTION,
        window_s: float = POWER_DROP_PROTECTION_WINDOW_S,
        confirmation_samples: int = POWER_DROP_PROTECTION_CONFIRMATION_SAMPLES,
    ) -> None:
        relative = float(relative_fraction)
        if not math.isfinite(relative) or not 0.0 < relative < 1.0:
            raise ValueError("功率下降保护比例必须在 0 和 1 之间")
        window = float(window_s)
        if not math.isfinite(window) or window <= 0.0:
            raise ValueError("功率下降保护窗口必须大于 0 秒")
        required_samples = int(confirmation_samples)
        if required_samples <= 0:
            raise ValueError("功率下降保护确认样本数必须大于 0")
        self.relative_fraction = relative
        self.window_s = window
        self.confirmation_samples = required_samples
        self.reference_power_w: float | None = None
        self.tripped = False
        self._samples: deque[tuple[float, float]] = deque()
        self._drop_confirmation_samples: deque[float] = deque(maxlen=required_samples)

    def reset(self) -> None:
        self.reference_power_w = None
        self.tripped = False
        self._samples.clear()
        self._drop_confirmation_samples.clear()

    def observe(
        self,
        power_w: float,
        elapsed_s: float | None = None,
    ) -> PowerDropProtectionResult:
        power = float(power_w)
        observed_at_s = time.monotonic() if elapsed_s is None else float(elapsed_s)
        reference = self.reference_power_w
        if self.tripped or not math.isfinite(power) or not math.isfinite(observed_at_s):
            return PowerDropProtectionResult(
                False,
                reference,
                power,
                confirmation_required=self.confirmation_samples,
            )

        if self._samples and observed_at_s < self._samples[-1][0]:
            self._samples.clear()
            self.reference_power_w = None
            self._drop_confirmation_samples.clear()

        self._samples.append((observed_at_s, power))
        cutoff_s = observed_at_s - self.window_s
        while len(self._samples) >= 2 and self._samples[1][0] <= cutoff_s:
            self._samples.popleft()

        if not self._samples or self._samples[0][0] > cutoff_s:
            self.reference_power_w = None
            self._drop_confirmation_samples.clear()
            return PowerDropProtectionResult(
                False,
                None,
                power,
                confirmation_required=self.confirmation_samples,
            )

        reference = self._samples[0][1]
        self.reference_power_w = reference
        if reference <= 0.0:
            self._drop_confirmation_samples.clear()
            return PowerDropProtectionResult(
                False,
                reference,
                power,
                confirmation_required=self.confirmation_samples,
            )

        threshold_w = reference * self.relative_fraction
        drop_w = reference - power
        comparison_margin = max(1e-12, threshold_w * 1e-12)
        if drop_w > threshold_w + comparison_margin:
            self._drop_confirmation_samples.append(power)
            confirmation_count = len(self._drop_confirmation_samples)
            if confirmation_count >= self.confirmation_samples:
                self.tripped = True
            return PowerDropProtectionResult(
                self.tripped,
                reference,
                power,
                drop_w,
                threshold_w,
                confirmation_count,
                self.confirmation_samples,
                tuple(self._drop_confirmation_samples),
            )

        self._drop_confirmation_samples.clear()
        return PowerDropProtectionResult(
            False,
            reference,
            power,
            max(0.0, drop_w),
            threshold_w,
            confirmation_required=self.confirmation_samples,
        )


class AutomaticTestOrchestrator:
    """Own the device-independent state and sequencing of an automatic test."""

    def __init__(self) -> None:
        self.state = AutomaticTestState.IDLE
        self.settings: AutomaticTestSettings | None = None
        self.currents: tuple[float, ...] = ()
        self.dwell_times_s: tuple[float, ...] = ()
        self.current_index = -1
        self.power_meter_ready = False
        self.spectrum_meter_ready = False
        self.pause_reason = ""
        self.paused_from_state = AutomaticTestState.IDLE

    @property
    def acquisition_ready(self) -> bool:
        spectrum_ready = (
            bool(self.settings is not None and not self.settings.use_spectrometer)
            or self.spectrum_meter_ready
        )
        return self.power_meter_ready and spectrum_ready

    @property
    def current_a(self) -> float | None:
        if 0 <= self.current_index < len(self.currents):
            return self.currents[self.current_index]
        return None

    @property
    def current_dwell_s(self) -> float:
        if 0 <= self.current_index < len(self.dwell_times_s):
            return self.dwell_times_s[self.current_index]
        return 0.0

    def start(
        self,
        settings: AutomaticTestSettings,
        *,
        power_meter_ready: bool,
        spectrum_meter_ready: bool,
    ) -> None:
        self.settings = settings
        self.currents = build_test_currents(settings)
        self.dwell_times_s = build_test_dwells(settings)
        self.current_index = 0
        self.power_meter_ready = bool(power_meter_ready)
        self.spectrum_meter_ready = bool(spectrum_meter_ready)
        self.pause_reason = ""
        self.state = AutomaticTestState.STARTING

    def set_state(self, state: AutomaticTestState) -> None:
        self.state = state

    def mark_power_meter_ready(self) -> None:
        self.power_meter_ready = True

    def mark_spectrum_meter_ready(self) -> None:
        self.spectrum_meter_ready = True

    def pause(self, reason: str) -> None:
        if self.state != AutomaticTestState.PAUSED:
            self.paused_from_state = self.state
        self.pause_reason = str(reason)
        self.state = AutomaticTestState.PAUSED

    def advance(self) -> bool:
        if self.current_index + 1 >= len(self.currents):
            return False
        self.current_index += 1
        return True

    def begin_ramp_down(self, start_current_a: float) -> tuple[float, ...]:
        if self.settings is None:
            raise ValueError("自动下电参数不可用")
        currents = build_ramp_down_currents(
            start_current_a,
            self.settings.ramp_down_step_a,
            maximum_current_a=self.settings.maximum_current_a,
        )
        self.state = AutomaticTestState.RAMPING_DOWN
        return currents

    def complete(self) -> None:
        self.state = AutomaticTestState.COMPLETED


def _to_centiampere(value: float, name: str) -> int:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name}必须是有限数值")
    return round(number * 100.0)


def _maximum_centiampere(maximum_current_a: float | None) -> int | None:
    if maximum_current_a is None:
        return None
    maximum = _to_centiampere(maximum_current_a, "最大电流")
    if maximum <= 0:
        raise ValueError("最大电流必须大于 0 A")
    return maximum


def _validate_sequence_size(point_count: int) -> None:
    if point_count > MAX_AUTOMATIC_SEQUENCE_POINTS:
        raise ValueError(
            f"自动测试点数不能超过 {MAX_AUTOMATIC_SEQUENCE_POINTS}；请增大电流步长"
        )


def build_test_currents(settings: AutomaticTestSettings) -> tuple[float, ...]:
    """Build the currents that require stability detection and a saved result."""
    mode = str(settings.current_plan_mode).strip().lower()
    if mode not in {"range", "custom"}:
        raise ValueError(f"不支持的电流计划模式：{settings.current_plan_mode}")

    initial = _to_centiampere(settings.initial_current_a, "初始电流")
    target = _to_centiampere(settings.target_current_a, "目标电流")
    step = _to_centiampere(settings.current_step_a, "电流间隔")
    maximum = _maximum_centiampere(settings.maximum_current_a)
    if initial <= 0 or target <= 0 or initial > target:
        raise ValueError("电流必须满足 0 < 初始电流 <= 目标电流")
    if maximum is not None and target > maximum:
        raise ValueError(f"目标电流不能超过 {maximum / 100.0:g} A")
    if step <= 0:
        raise ValueError("电流间隔必须大于 0 A")

    hold_currents: list[int] = []
    if mode == "custom":
        if not settings.custom_current_points:
            raise ValueError("至少需要一个指定停留点")
        for index, point in enumerate(settings.custom_current_points, start=1):
            current = _to_centiampere(point.current_a, f"第 {index} 个指定停留点")
            if current < initial or current > target:
                raise ValueError(
                    f"第 {index} 个指定停留点必须位于初始电流与目标电流之间"
                )
            if hold_currents and current <= hold_currents[-1]:
                raise ValueError("指定停留点必须严格递增且不能重复")
            dwell_s = float(point.dwell_s)
            if not math.isfinite(dwell_s) or dwell_s <= 0.0:
                raise ValueError(f"第 {index} 个指定停留点的停留时间必须大于 0 s")
            if dwell_s > MAX_CUSTOM_POINT_DWELL_S:
                raise ValueError(
                    f"第 {index} 个指定停留点的停留时间不能超过 {MAX_CUSTOM_POINT_DWELL_S:g} s"
                )
            hold_currents.append(current)
        if settings.custom_hold_ramp_enabled:
            _validate_sequence_size(len(hold_currents))
            return tuple(value / 100.0 for value in hold_currents)

    step_count = (target - initial + step - 1) // step
    _validate_sequence_size(step_count + 1)
    currents = {min(target, initial + index * step) for index in range(step_count + 1)}
    currents.update(hold_currents)
    _validate_sequence_size(len(currents))
    return tuple(value / 100.0 for value in sorted(currents))


def build_test_dwells(settings: AutomaticTestSettings) -> tuple[float, ...]:
    """Return post-stability dwell time aligned with every planned current."""
    currents = build_test_currents(settings)
    if settings.aging_record_times_s:
        return (0.0,) * (len(currents) - 1) + (settings.aging_record_times_s[-1],)
    if str(settings.current_plan_mode).strip().lower() != "custom":
        return (0.0,) * len(currents)
    holds = {
        _to_centiampere(point.current_a, "指定停留点"): float(point.dwell_s)
        for point in settings.custom_current_points
    }
    return tuple(holds.get(_to_centiampere(current, "测试点"), 0.0) for current in currents)


def automatic_post_stable_delay_s(index: int, point_count: int) -> float:
    """Return the confirmation delay after a point first reaches stability."""
    if point_count <= 0 or index < 0 or index >= point_count:
        raise ValueError("测试点索引超出范围")
    return (
        FINAL_AUTO_POST_STABLE_DELAY_S
        if index == point_count - 1
        else ORDINARY_AUTO_POST_STABLE_DELAY_S
    )


def build_custom_hold_ramp_currents(
    start_current_a: float,
    target_current_a: float,
    step_a: float = SERIAL_RAMP_STEP_A,
) -> tuple[float, ...]:
    """Build serial supply setpoints, including the requested measurement current."""
    start = _to_centiampere(start_current_a, "当前电流")
    target = _to_centiampere(target_current_a, "指定停留电流")
    step = _to_centiampere(step_a, "升流步长")
    if start < 0:
        raise ValueError("当前电流必须大于或等于 0 A")
    if target <= 0:
        raise ValueError("指定停留电流必须大于 0 A")
    if target < start:
        raise ValueError("指定停留电流不能小于当前输出电流")
    if step <= 0:
        raise ValueError("升流步长必须大于 0 A")
    if target == start:
        return ()

    step_count = (target - start + step - 1) // step
    _validate_sequence_size(step_count)
    return tuple(
        min(target, start + index * step) / 100.0
        for index in range(1, step_count + 1)
    )


def build_ramp_down_currents(
    start_current_a: float,
    step_a: float,
    *,
    maximum_current_a: float | None = MAX_CURRENT_CENTIAMPS / 100.0,
) -> tuple[float, ...]:
    """Build descending setpoints after a completed or aborted test."""
    current = _to_centiampere(start_current_a, "当前电流")
    step = _to_centiampere(step_a, "下电步长")
    maximum = _maximum_centiampere(maximum_current_a)
    if current < 0:
        raise ValueError("当前电流必须大于或等于 0 A")
    if maximum is not None and current > maximum:
        raise ValueError(f"当前电流不能超过 {maximum / 100.0:g} A")
    if step <= 0:
        raise ValueError("下电步长必须大于 0 A")

    step_count = (current + step - 1) // step
    _validate_sequence_size(step_count)
    currents = [max(0, current - index * step) for index in range(1, step_count + 1)]
    return tuple(value / 100.0 for value in currents)


def validate_automatic_test_settings(
    settings: AutomaticTestSettings,
    *,
    stable_window_s: float,
    power_observation_s: float = 0.,
    post_stable_delay_s: float,
    minimum_ramp_down_interval_s: float = MIN_POWER_SUPPLY_COMMAND_INTERVAL_S,
    auto_integration: bool = False,
) -> AutomaticTestSettings:
    """Validate settings shared by the UI and automatic runner."""
    currents = build_test_currents(settings)
    build_test_dwells(settings)
    build_ramp_down_currents(
        currents[-1],
        settings.ramp_down_step_a,
        maximum_current_a=settings.maximum_current_a,
    )
    if (
        not math.isfinite(settings.ramp_down_interval_s)
        or settings.ramp_down_interval_s < 0.0
    ):
        raise ValueError("下电间隔必须为大于或等于 0 的有限数值")
    if settings.ramp_down_interval_s < minimum_ramp_down_interval_s:
        raise ValueError(f"下电间隔不能小于 {minimum_ramp_down_interval_s:g} s")
    stable_window = float(stable_window_s)
    post_stable_delay = float(post_stable_delay_s)
    if not math.isfinite(stable_window) or stable_window <= 0.0:
        raise ValueError("稳定窗口必须大于 0 s")
    if not math.isfinite(post_stable_delay) or post_stable_delay < 0.0:
        raise ValueError("稳定后等待时间必须大于或等于 0 s")
    power_time = power_observation_s or stable_window
    spectrum_time = stable_window if settings.use_spectrometer else 0.
    stability_time_s = power_time + spectrum_time if auto_integration else max(power_time, spectrum_time)
    minimum_timeout_s = stability_time_s + post_stable_delay
    if not settings.aging_record_times_s and (
        not math.isfinite(settings.point_timeout_s) or settings.point_timeout_s < minimum_timeout_s
    ):
        raise ValueError(f"单点超时不能小于 {minimum_timeout_s:.1f} s")
    if not math.isfinite(settings.pause_ramp_down_timeout_s) or settings.pause_ramp_down_timeout_s < 0.0:
        raise ValueError("暂停安全下电等待时间必须大于或等于 0 s")
    return settings
