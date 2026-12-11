"""Pure measurement, stability, and record formatting logic."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from statistics import median
from typing import Deque, Iterable




CSV_HEADER = [
    "timestamp",
    "elapsed_s",
    "set_current_a",
    "output_current_a",
    "output_voltage_v",
    "power_w",
    "peak_wavelength_nm",
    "centroid_nm",
    "fwhm_nm",
    "stable_span_w",
    "stable_window_s",
    "spectrum_csv_path",
]

@dataclass(frozen=True)
class StabilityResult:
    stable: bool
    span_w: float
    window_s: float
    sample_count: int
    median_w: float
    stability_percent: float = math.nan
    stable_duration_s: float = 0.0
    effective_limit_w: float = math.nan
    drift_w: float = math.nan
    drift_limit_w: float = math.nan
    drift_exceeded: bool = False
    two_sigma_w: float = math.nan


@dataclass(frozen=True)
class CombinedMeasurement:
    elapsed_s: float
    set_current_a: float
    output_current_a: float
    output_voltage_v: float
    power_w: float
    peak_wavelength_nm: float
    centroid_nm: float
    fwhm_nm: float
    stable_span_w: float
    stable_window_s: float
    spectrum_csv_path: str = ""


class _AbsoluteWindowStabilityDetector:
    """Conservative absolute-window detector for wavelength stability.

    A stable result requires enough continuously sampled data, an acceptable
    robust peak-to-peak span, and no meaningful fitted drift or shift between
    the beginning and end of the window. One isolated interior spike may be
    ignored, but a new endpoint or a sustained level change is never treated
    as a spike.
    """

    MIN_SAMPLE_COUNT = 5
    MAX_SAMPLE_GAP_FRACTION = 0.5
    MAX_CENTER_SHIFT_FRACTION = 0.5
    MAX_FITTED_DRIFT_FRACTION = 0.25
    EXIT_TOLERANCE_MULTIPLIER = 1.5

    def __init__(self, window_s: float, tolerance: float) -> None:
        if window_s <= 0:
            raise ValueError("稳定窗口必须大于 0 秒")
        if tolerance < 0:
            raise ValueError("允许波动必须大于或等于 0")
        self.window_s = float(window_s)
        self.tolerance = float(tolerance)
        self._samples: Deque[tuple[float, float]] = deque()
        self._stable_latched = False

    @property
    def active_tolerance(self) -> float:
        """Return the entry or wider exit threshold used for the next sample."""
        multiplier = self.EXIT_TOLERANCE_MULTIPLIER if self._stable_latched else 1.0
        return self.tolerance * multiplier

    def reset(self) -> None:
        self._samples.clear()
        self._stable_latched = False

    def _remove_isolated_spike(
        self,
        samples: list[tuple[float, float]],
        tolerance: float,
    ) -> list[tuple[float, float]]:
        """Remove at most one clear, single-sample interior impulse."""
        if len(samples) < self.MIN_SAMPLE_COUNT or tolerance <= 0.0:
            return samples

        candidates: list[tuple[float, int]] = []
        neighbor_limit = tolerance * self.MAX_CENTER_SHIFT_FRACTION
        for index in range(1, len(samples) - 1):
            previous_power = samples[index - 1][1]
            power = samples[index][1]
            next_power = samples[index + 1][1]
            neighbor_center = (previous_power + next_power) / 2.0
            deviation = abs(power - neighbor_center)
            if abs(previous_power - next_power) <= neighbor_limit and deviation > tolerance:
                candidates.append((deviation, index))

        if not candidates:
            return samples
        _deviation, spike_index = max(candidates)
        return samples[:spike_index] + samples[spike_index + 1 :]

    def _unstable_result(
        self,
        span: float,
        covered_s: float,
        median_w: float = math.nan,
    ) -> StabilityResult:
        self._stable_latched = False
        return StabilityResult(False, span, covered_s, len(self._samples), median_w)

    def add_sample(self, elapsed_s: float, power_w: float) -> StabilityResult:
        elapsed = float(elapsed_s)
        power = float(power_w)
        if not math.isfinite(elapsed) or not math.isfinite(power):
            self.reset()
            return self._unstable_result(math.inf, 0.0)

        if self._samples and elapsed < self._samples[-1][0]:
            # A restarted clock must not be combined with the previous run.
            self.reset()
        elif self._samples and elapsed == self._samples[-1][0]:
            # Replacing a duplicate timestamp avoids manufacturing sample
            # density when a source retries the same acquisition instant.
            self._samples.pop()

        self._samples.append((elapsed, power))
        cutoff = elapsed - self.window_s
        # Keep the sample immediately before the window cutoff.  A fixed polling
        # interval rarely lands exactly on the cutoff (for example, 2.99 s for a
        # 3.00 s window).  Removing that boundary sample first can make the
        # apparent coverage remain just below the requested window forever.
        # Retaining it makes the span check slightly more conservative while
        # allowing a fully stable window to be recognised despite poll jitter.
        while len(self._samples) > 1 and self._samples[1][0] <= cutoff:
            self._samples.popleft()

        samples = list(self._samples)
        active_tolerance = self.active_tolerance
        filtered_samples = self._remove_isolated_spike(samples, active_tolerance)
        powers = [sample[1] for sample in filtered_samples]
        span = max(powers) - min(powers) if powers else math.inf
        median_w = median(powers) if powers else math.nan
        covered_s = self._samples[-1][0] - self._samples[0][0] if len(self._samples) >= 2 else 0.0
        window_margin = max(1e-12, self.window_s * 1e-12)
        if covered_s + window_margin < self.window_s or len(filtered_samples) < self.MIN_SAMPLE_COUNT:
            return self._unstable_result(span, covered_s, median_w)

        gaps = [
            samples[index][0] - samples[index - 1][0]
            for index in range(1, len(samples))
        ]
        if gaps and max(gaps) > self.window_s * self.MAX_SAMPLE_GAP_FRACTION:
            return self._unstable_result(span, covered_s, median_w)

        section_size = max(2, len(filtered_samples) // 3)
        beginning_center = median(sample[1] for sample in filtered_samples[:section_size])
        ending_center = median(sample[1] for sample in filtered_samples[-section_size:])
        center_shift = abs(ending_center - beginning_center)
        mean_elapsed = math.fsum(sample[0] for sample in filtered_samples) / len(filtered_samples)
        mean_power = math.fsum(sample[1] for sample in filtered_samples) / len(filtered_samples)
        elapsed_variance = math.fsum(
            (sample[0] - mean_elapsed) ** 2 for sample in filtered_samples
        )
        fitted_slope = (
            math.fsum(
                (sample[0] - mean_elapsed) * (sample[1] - mean_power)
                for sample in filtered_samples
            )
            / elapsed_variance
            if elapsed_variance > 0.0
            else math.inf
        )
        comparison_margin = max(1e-12, active_tolerance * 1e-12)
        candidate_stable = (
            span <= active_tolerance + comparison_margin
            and center_shift
            <= active_tolerance * self.MAX_CENTER_SHIFT_FRACTION + comparison_margin
            and abs(fitted_slope) * self.window_s
            <= self.tolerance * self.MAX_FITTED_DRIFT_FRACTION + comparison_margin
        )
        if not candidate_stable:
            return self._unstable_result(span, covered_s, median_w)

        self._stable_latched = True
        return StabilityResult(True, span, covered_s, len(self._samples), median_w)


class WavelengthStabilityDetector(_AbsoluteWindowStabilityDetector):
    """Time-window stability detector for spectral centroid wavelength."""


class PowerStabilityDetector:
    """One power criterion for every meter/current: relative 2-sigma AND drift.

    Completed SN-learned jump pairs are treated as measurement noise. Historical
    span/floor arguments remain accepted for callers, but no longer set limits.
    """

    MIN_SAMPLE_COUNT = 5
    MAX_SAMPLE_GAP_FRACTION = 0.5
    PROGRESS_JUMP_LIMIT_MULTIPLIER = 1.75

    def __init__(
        self,
        window_s: float,
        stability_limit_percent: float,
        absolute_span_limit_w: float | None = None,
        absolute_floor_w: float = 0.0,
        noise_jump_w: float = 0.0,
    ) -> None:
        if window_s <= 0:
            raise ValueError("稳定窗口必须大于 0 秒")
        if stability_limit_percent < 0:
            raise ValueError("稳定度限值必须大于或等于 0%")
        if absolute_span_limit_w is not None and (
            not math.isfinite(float(absolute_span_limit_w))
            or float(absolute_span_limit_w) < 0.0
        ):
            raise ValueError("功率峰峰值限值必须大于或等于 0 W")
        self.window_s = float(window_s)
        self.stability_limit_percent = float(stability_limit_percent)
        self.absolute_span_limit_w = None
        if not math.isfinite(float(absolute_floor_w)) or absolute_floor_w < 0:
            raise ValueError("功率判稳绝对下限必须是大于或等于 0 W 的有限数值")
        self.absolute_floor_w = 0.0
        if not math.isfinite(noise_jump_w) or noise_jump_w < 0:
            raise ValueError("功率计跳动量必须是非负有限数值")
        self.noise_jump_w = float(noise_jump_w)
        self._samples: Deque[tuple[float, float]] = deque()

    def _repeated_noise_length(self, powers: Iterable[float]) -> int:
        """Length of the leading lit two-level trace with two round trips."""
        if self.noise_jump_w <= 0:
            return 0
        epsilon = max(1e-12, self.noise_jump_w * 1e-6)
        values = iter(powers)
        previous = next(values, None)
        if previous is None or previous <= epsilon:
            return 0
        low = high = previous
        total = previous
        upward = downward = length = 0
        for count, power in enumerate(values, 2):
            low, high = min(low, power), max(high, power)
            change = power - previous
            if low <= epsilon or high - low > self.noise_jump_w + epsilon:
                break
            if abs(change) > epsilon:
                if abs(abs(change) - self.noise_jump_w) > epsilon:
                    break
                upward += change > 0
                downward += change < 0
            total += power
            if (
                min(upward, downward) >= 2
                and abs(upward - downward) <= 1
                and total / count > self.noise_jump_w
            ):
                length = count
            previous = power
        return length

    def _is_repeated_noise(self, powers: list[float]) -> bool:
        return bool(powers) and self._repeated_noise_length(powers) == len(powers)

    def _relative_limits(self, mean_w: float) -> tuple[float, float]:
        relative_w = mean_w * self.stability_limit_percent / 100.0 if mean_w > 0 else math.nan
        return relative_w, relative_w

    @staticmethod
    def _within(value: float, limit: float) -> bool:
        return value <= limit + max(1e-12, abs(limit) * 1e-12)

    def _relative_stable(self, mean_w: float, two_sigma_w: float, drift_w: float) -> bool:
        limit_w, drift_limit_w = self._relative_limits(mean_w)
        return (mean_w > 0 and self._within(two_sigma_w, limit_w)
                and self._within(drift_w, drift_limit_w))

    def reset(self) -> None:
        self._samples.clear()

    def _stable_duration_s(self) -> float:
        """Length of the latest qualifying sample suffix, for display only."""
        if len(self._samples) < 2:
            return 0.0
        newest = self._samples[-1][0]
        previous = newest
        recent = []
        for elapsed, power in reversed(self._samples):
            if previous - elapsed > self.window_s * self.MAX_SAMPLE_GAP_FRACTION:
                break
            recent.append((elapsed, power))
            previous = elapsed
        # Look ahead for repeated jumps within this continuous trace.
        noise_count = self._repeated_noise_length(power for _, power in recent)
        mean = variance_sum = duration = 0.0
        mean_time = time_variance_sum = covariance_sum = 0.0
        previous_power = recent[0][1]
        for count, (elapsed, power) in enumerate(recent, 1):
            if count > 1 and count > noise_count:
                # A clear adjacent jump bounds progress immediately. Ordinary
                # noise needs enough samples for the variance and drift tests.
                pair_mean = (previous_power + power) / 2.0
                limit_w, _ = self._relative_limits(pair_mean)
                if not self._within(abs(power - previous_power), limit_w * self.PROGRESS_JUMP_LIMIT_MULTIPLIER):
                    break
            previous_power = power
            delta = power - mean
            mean += delta / count
            variance_sum += delta * (power - mean)
            # Welford covariance keeps suffix progress consistent with the
            # complete-window trend test without rescanning each suffix.
            time_offset = elapsed - newest
            delta_time = time_offset - mean_time
            mean_time += delta_time / count
            time_variance_sum += delta_time * (time_offset - mean_time)
            covariance_sum += delta_time * (power - mean)
            if count >= self.MIN_SAMPLE_COUNT and count > noise_count:
                two_sigma = 2.0 * math.sqrt(max(0.0, variance_sum) / (count - 1))
                drift = abs(covariance_sum / time_variance_sum) * (newest - elapsed) if time_variance_sum > 0 else 0.0
                if not self._relative_stable(mean, two_sigma, drift):
                    break
            if count > 1 and mean > 0:
                duration = newest - elapsed
        return min(self.window_s, max(0.0, duration))

    def _result(
        self,
        *,
        stable: bool,
        span_w: float,
        covered_s: float,
        median_w: float = math.nan,
        stability_percent: float = math.nan,
        effective_limit_w: float = math.nan,
        drift_w: float = math.nan,
        drift_limit_w: float = math.nan,
        drift_exceeded: bool = False,
        two_sigma_w: float = math.nan,
    ) -> StabilityResult:
        return StabilityResult(
            stable=stable,
            span_w=span_w,
            window_s=covered_s,
            sample_count=len(self._samples),
            median_w=median_w,
            stability_percent=stability_percent,
            stable_duration_s=self.window_s if stable else self._stable_duration_s(),
            effective_limit_w=effective_limit_w,
            drift_w=drift_w,
            drift_limit_w=drift_limit_w,
            drift_exceeded=drift_exceeded,
            two_sigma_w=two_sigma_w,
        )

    def add_sample(self, elapsed_s: float, power_w: float) -> StabilityResult:
        elapsed = float(elapsed_s)
        power = float(power_w)
        if not math.isfinite(elapsed) or not math.isfinite(power):
            self.reset()
            return self._result(stable=False, span_w=math.inf, covered_s=0.0)

        if self._samples and elapsed < self._samples[-1][0]:
            self.reset()
        elif self._samples and elapsed == self._samples[-1][0]:
            self._samples.pop()

        self._samples.append((elapsed, power))
        cutoff = elapsed - self.window_s
        while len(self._samples) > 1 and self._samples[1][0] <= cutoff:
            self._samples.popleft()

        samples = list(self._samples)
        powers = [sample[1] for sample in samples]
        span_w = max(powers) - min(powers) if powers else math.inf
        median_w = median(powers) if powers else math.nan
        covered_s = samples[-1][0] - samples[0][0] if len(samples) >= 2 else 0.0
        window_margin = max(1e-12, self.window_s * 1e-12)
        if covered_s + window_margin < self.window_s or len(samples) < self.MIN_SAMPLE_COUNT:
            return self._result(
                stable=False,
                span_w=span_w,
                covered_s=covered_s,
                median_w=median_w,
            )

        gaps = [samples[index][0] - samples[index - 1][0] for index in range(1, len(samples))]
        if gaps and max(gaps) > self.window_s * self.MAX_SAMPLE_GAP_FRACTION:
            return self._result(
                stable=False,
                span_w=span_w,
                covered_s=covered_s,
                median_w=median_w,
            )

        mean_w = math.fsum(powers) / len(powers)
        two_sigma_w = math.inf
        if mean_w <= 0.0:
            stability_percent = math.inf
        else:
            sample_variance = math.fsum((value - mean_w) ** 2 for value in powers) / (
                len(powers) - 1
            )
            two_sigma_w = 2.0 * math.sqrt(sample_variance)
            stability_percent = two_sigma_w / mean_w * 100.0
        effective_limit_w, drift_limit_w = self._relative_limits(mean_w)
        offsets = [sample[0] - samples[0][0] for sample in samples]
        mean_time = math.fsum(offsets) / len(offsets)
        time_variance = math.fsum((offset - mean_time) ** 2 for offset in offsets)
        covariance = math.fsum((offset - mean_time) * (power - mean_w) for offset, power in zip(offsets, powers))
        drift_w = abs(covariance / time_variance) * covered_s if time_variance > 0 else math.inf
        drift_exceeded = mean_w > 0 and not self._within(drift_w, drift_limit_w)
        stable = self._relative_stable(mean_w, two_sigma_w, drift_w)
        if self._is_repeated_noise(powers):
            stable = True
            drift_exceeded = False
        return self._result(
            stable=stable,
            span_w=span_w,
            covered_s=covered_s,
            median_w=median_w,
            stability_percent=stability_percent,
            effective_limit_w=effective_limit_w,
            drift_w=drift_w,
            drift_limit_w=drift_limit_w,
            drift_exceeded=drift_exceeded,
            two_sigma_w=two_sigma_w,
        )


def build_set_current_command(current_a: float) -> list[int]:
    value = float(current_a)
    if not math.isfinite(value) or value < 0.0 or value > 20.0:
        raise ValueError("电流必须在 0 至 20 A 范围内")
    centiampere = round(value * 100)
    if centiampere > 2000:
        raise ValueError("电流必须在 0 至 20 A 范围内")
    integer_part, decimal_part = divmod(centiampere, 100)
    return [0xB4, 0xFF, integer_part, decimal_part]


def decode_i2c_value(data: Iterable[int]) -> float:
    values = list(data)
    if len(values) < 4:
        raise ValueError("I2C 响应至少需要包含 4 个字节")
    return float(values[2]) + float(values[3]) / 100.0


def format_float(value: float, decimals: int = 3) -> str:
    number = float(value)
    if not math.isfinite(number):
        return ""
    return f"{number:.{decimals}f}"


def format_current(value: float) -> str:
    number = float(value)
    if not math.isfinite(number):
        return ""
    return f"{number:.1f}".rstrip("0").rstrip(".")


def record_to_row(timestamp: str, measurement: CombinedMeasurement) -> list[str]:
    return [
        timestamp,
        format_float(measurement.elapsed_s),
        format_current(measurement.set_current_a),
        format_float(measurement.output_current_a),
        format_float(measurement.output_voltage_v),
        format_float(measurement.power_w),
        format_float(measurement.peak_wavelength_nm),
        format_float(measurement.centroid_nm),
        format_float(measurement.fwhm_nm),
        format_float(measurement.stable_span_w),
        format_float(measurement.stable_window_s),
        measurement.spectrum_csv_path,
    ]


def spectrum_curve_to_rows(wavelength: Iterable[float], intensity: Iterable[float]) -> list[list[str]]:
    wavelength_values = list(wavelength)
    intensity_values = list(intensity)
    if len(wavelength_values) != len(intensity_values):
        raise ValueError("波长和强度数据的长度必须一致")

    rows = [["wavelength_nm", "intensity"]]
    for x, y in zip(wavelength_values, intensity_values):
        rows.append([f"{float(x):.6f}", f"{float(y):.6f}"])
    return rows
