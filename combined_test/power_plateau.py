"""One causal detector for all LIV meters. Samples use seconds and calibrated watts."""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from statistics import median

ALGORITHM = "power-plateau-v3"
ENTRY_S = 2
CONFIRM_S = 8
EARLIEST_S = ENTRY_S + CONFIRM_S
LIMIT_PERCENT = .2
QUANTIZATION_FACTOR = 1.5
CENTER_RATIO = .0005
LONG_RATIO = .001
MAX_GAP_S = .25
EPS = 1e-9


def maximum_gap(ophir: bool, interval_ms: float) -> float:
    return MAX_GAP_S if ophir else max(MAX_GAP_S, min(.75, interval_ms*.003))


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


def mean(values):
    return math.fsum(values) / len(values)


def spread(values):
    avg = mean(values)
    return 2 * math.sqrt(math.fsum((p - avg)**2 for p in values) / (len(values)-1))


def long_metrics(seconds):
    # Complete pairs from the start of the window; estimate the change over the observed duration.
    pairs = [(a+b)/2 for a, b in zip(seconds[::2], seconds[1::2])]
    n = len(seconds)
    avg = mean(seconds)
    slope = math.fsum((i-(n-1)/2)*(p-avg) for i, p in enumerate(seconds)) * 12 / (n*(n*n-1))
    return max(pairs)-min(pairs), abs(slope)*n


def observed_step(values: list[float]) -> float:
    """Infer only a recurring two- or three-code grid, never a noise amplitude."""
    low, high = min(values), max(values)
    span = high - low
    if span <= 1e-12:
        return 0.
    tol = max(1e-12, span * 1e-6)
    middle = (high + low) / 2
    has_middle = False
    for value in values:
        if value-low <= tol or high-value <= tol:
            continue
        if abs(value-middle) > tol:
            return 0.
        has_middle = True
    step = span / 2 if has_middle else span
    # Don't interpret large oscillations or a single directional step as resolution.
    if low < 10*step - tol:
        return 0.
    up = down = 0
    for a, b in zip(values, values[1:]):
        if abs(abs(b-a)-step) <= tol:
            up += b > a
            down += b < a
    return step if min(up, down) >= 2 else 0.


def bins(samples, end, count):
    """Right-closed one-second bins, never duplicate a sample at a boundary."""
    groups = [[] for _ in range(count)]
    for t, p in reversed(samples):
        index = int(end-t+EPS)
        if index >= count:
            break
        groups[count-1-index].append(p)
    return groups


class PowerStabilityDetector:
    """Observe 2 s before starting a separate uninterrupted 8 s confirmation."""

    def __init__(self, *, gap_s=MAX_GAP_S, min_per_second=2):
        self.gap_s = gap_s
        self.min_per_second = min_per_second
        self.reset()

    def reset(self):
        self._samples = deque()
        self._since = None
        self._checked_seconds = 0
        self._token = None
        self._step = 0.

    def add_sample(self, elapsed_s, power_w, *, token="", step_w=0.):
        if not math.isfinite(elapsed_s) or not math.isfinite(power_w) or power_w <= 0:
            self.reset()
            return StabilityResult(False, math.inf, 0., 0, math.nan)
        t = elapsed_s
        if (token != self._token or (self._samples and
                not 0 < t-self._samples[-1][0] <= self.gap_s+EPS)):
            self.reset()
        self._token = token
        self._samples.append((t, power_w))
        while len(self._samples) > 1 and self._samples[1][0] <= t-CONFIRM_S+EPS:
            self._samples.popleft()
        covered = t-self._samples[0][0]
        groups = bins(self._samples, t, ENTRY_S)
        values = groups[1]+groups[0]
        span = max(values)-min(values)
        if covered < ENTRY_S-EPS or min(map(len, groups)) < self.min_per_second:
            self._since = None
            return StabilityResult(False, span, covered, len(values), median(values))
        avg = mean(values)
        sigma = spread(values)
        # The driver supplies a calibrated watts/count value when available.
        q = step_w if math.isfinite(step_w) and step_w > 0 else observed_step(values)
        if q and self._step and not math.isclose(q, self._step, rel_tol=.001):
            self.reset()
            return self.add_sample(t, power_w, token=token, step_w=step_w)
        if q:
            self._step = q
        limit = max(avg * LIMIT_PERCENT / 100, QUANTIZATION_FACTOR * q)
        shift = abs(mean(groups[1])-mean(groups[0]))
        # A finite count of adjacent codes shifts even a stationary mean.
        # Fixed allowances depend on resolution and sample count, never on the
        # observed deviation. Cap below half a code to reject a one-way step.
        samples_per_s = min(map(len, groups))
        center_limit = max(avg * CENTER_RATIO, q * min(.45, 2 / math.sqrt(samples_per_s)))
        jump = abs(power_w-median(values[1:]))
        drift = shift > center_limit+1e-12
        if sigma > limit+1e-12 or drift or jump > 2*limit+1e-12:
            self._since = None
        elif self._since is None:
            self._since = t
            self._checked_seconds = 0
        duration = 0. if self._since is None else t-self._since
        count = min(CONFIRM_S, int(duration+EPS))
        # Compare complete pairs aligned to the confirmation start, not hundreds
        # of overlapping partial looks. Once accepted, guard the rolling 8 s.
        if count == CONFIRM_S or (count >= 4 and count % 2 == 0 and count != self._checked_seconds):
            self._checked_seconds = count
            history = bins(self._samples, t, count)
            if min(map(len, history)) < self.min_per_second:
                self._since = None
            else:
                seconds = list(map(mean, history))
                width, change = long_metrics(seconds)
                base = mean(seconds)*LONG_RATIO
                # The longer observation has a tighter ceiling than the entry test.
                # Width compares two-second means. The fitted trend uses all seconds.
                width_limit = max(base, q * min(.35, 2 / math.sqrt(2 * min(map(len, history)))))
                trend_limit = max(base, q * min(.25, 3 / math.sqrt(sum(map(len, history)))))
                drift = width > width_limit + 1e-12 or change > trend_limit + 1e-12
                if drift:
                    self._since = None
        if self._since is None:
            duration = 0.
        stable = duration >= CONFIRM_S-EPS
        # Keep the LIV median over the confirmed interval, not the final frame.
        powers = [p for ts, p in self._samples if ts >= t-CONFIRM_S-EPS] if stable else values
        return StabilityResult(stable, max(powers)-min(powers), CONFIRM_S if stable else covered,
                               len(powers), median(powers), sigma/avg*100,
                               CONFIRM_S if stable else duration, limit, shift, center_limit, drift, sigma)
