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
OPHIR_1500W_CONFIRM_S = 5
LIMIT_PERCENT = .2
OPHIR_1500W_FLOOR_W = .275
OPHIR_1500W_SPREAD_RATIO = .011
OPHIR_1500W_SPREAD_MAX_W = 3.3
OPHIR_1500W_JUMP_W = .5  # Independent of the normal oscillation allowance.
OPHIR_1500W_FINE_RANGE_W = 300.  # Raw sensor watts, before the probe's software gain.
OPHIR_DRIFT_HORIZON_S = 8
OPHIR_TREND_S = 2 * OPHIR_DRIFT_HORIZON_S
QUANTIZATION_FACTOR = 1.5
CENTER_RATIO = .0005
LONG_RATIO = .001
MAX_GAP_S = .25
EPS = 1e-9


def power_confirmation_s(ophir_1500w: bool) -> int:
    return OPHIR_1500W_CONFIRM_S if ophir_1500w else CONFIRM_S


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
    review_reason: str = ""


def mean(values):
    return math.fsum(values) / len(values)


def spread(values):
    avg = mean(values)
    return 2 * math.sqrt(math.fsum((p - avg)**2 for p in values) / (len(values)-1))


def long_metrics(seconds):
    # Complete pairs from the start of the window; estimate the change over the observed duration.
    pairs = [(a+b)/2 for a, b in zip(seconds[::2], seconds[1::2])]
    n = len(seconds)
    if n % 2:
        # Include the newest second in odd windows, sharing its neighbour.
        pairs.append(mean(seconds[-2:]))
    avg = mean(seconds)
    slope = math.fsum((i-(n-1)/2)*(p-avg) for i, p in enumerate(seconds)) * 12 / (n*(n*n-1))
    return max(pairs)-min(pairs), abs(slope)*n


def ophir_1500w_limit(power_w):
    """Calibrated watts only. Observed noise must never raise its own limit."""
    return min(OPHIR_1500W_SPREAD_MAX_W, max(OPHIR_1500W_FLOOR_W, power_w * OPHIR_1500W_SPREAD_RATIO))


def ophir_window_reason(seconds, width, change, base, rolling):
    limit = ophir_1500w_limit(mean(seconds))
    # A single code transition in 4 s can look like a ramp. Evaluate
    # direction only over the full confirmation, including rolling windows.
    n = len(seconds)
    if n < OPHIR_1500W_CONFIRM_S:
        return "noise" if width > limit + EPS else ""
    travel = math.fsum(abs(b-a) for a, b in zip(seconds, seconds[1:]))
    net = abs(seconds[-1] - seconds[0])
    if net > base + EPS and net >= .75 * travel:
        return "drift"
    # Reject a fitted change above the normal drift allowance if the line
    # explains at least 75% of the variance (R²), even with small reversals.
    avg = mean(seconds)
    total = math.fsum((p-avg)**2 for p in seconds)
    fitted = (change/n)**2 * n*(n*n-1)/12
    # An excursion that reverses within the window can have a large fitted
    # slope. In rolling mode bound its spread and separately check direction.
    if change > base + EPS and fitted >= .75 * total:
        return "drift"
    if not rolling:
        return "noise" if max(width, change) > limit + EPS else ""
    return "swing" if max(width, spread(seconds)) > limit + EPS else ""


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


def append_window(samples, sample, duration):
    samples.append(sample)
    cutoff = sample[0] - duration + EPS
    while len(samples) > 1 and samples[1][0] <= cutoff:
        samples.popleft()
    return sample[0] - samples[0][0]


def bins(samples, end, count, *, per_second=1):
    """Right-closed time bins, never duplicate a sample at a boundary."""
    groups = [[] for _ in range(count)]
    for t, p in reversed(samples):
        index = int((end-t+EPS)*per_second)
        if index >= count:
            break
        groups[count-1-index].append(p)
    return groups


class PowerStabilityDetector:
    """Observe 2 s before starting the probe-specific confirmation."""

    def __init__(self, *, gap_s=MAX_GAP_S, min_per_second=2, ophir_1500w=False, software_gain=1.):
        self.ophir_1500w = ophir_1500w
        self.confirm_s = power_confirmation_s(ophir_1500w)
        self._software_gain = software_gain
        self.gap_s = gap_s
        self.min_per_second = min_per_second
        self.reset()

    def reset(self):
        self._samples = deque()
        self._trend_samples = deque() if self.ophir_1500w else None
        self._since = None
        self._checked_seconds = 0
        self._token = None
        self._step = 0.

    def _repeated_ophir_tick(self):
        """Recognize a recurring raw 1 W transition, never infer a step from a spike."""
        gain = self._software_gain
        if not self.ophir_1500w or not math.isfinite(gain) or gain <= 0:
            return False
        # Inspect only the uninterrupted history already kept for drift. An
        # off-grid reading or skipped code ends the evidence for this range.
        previous = boundary = None
        rises = falls = crossings = 0
        for _, calibrated in reversed(self._trend_samples):
            raw = calibrated / gain
            if not math.isfinite(raw) or raw < OPHIR_1500W_FINE_RANGE_W - EPS:
                break
            code = round(raw)
            if abs(raw - code) > 1e-6:
                break
            if previous is not None and previous != code:
                if abs(previous - code) != 1:
                    break
                if boundary is None:
                    boundary = min(previous, code)
                crossings += min(previous, code) == boundary
                rises += previous > code
                falls += previous < code
                # The current pair must have crossed both ways before this
                # transition. A new high/low still trips the jump guard.
                if crossings >= 3 and min(rises, falls) >= 2:
                    return True
            previous = code
        return False

    def _ophir_sustained_drift(self, t):
        """Look for a moving centre even when cycles obscure the linear fit."""
        count = min(OPHIR_TREND_S, int(t - self._trend_samples[0][0] + EPS))
        if count < ENTRY_S + self.confirm_s:
            return True
        # Equal time weights keep poll jitter from moving the centre. The
        # Ophir acquisition gap is at most 250 ms. Never fill missing bins.
        hz = 4
        groups = bins(self._trend_samples, t, count*hz, per_second=hz)
        if not all(groups):
            return True
        cells = list(map(mean, groups))
        averages = [mean(cells[i:i+hz]) for i in range(len(cells)-hz+1)]
        base = mean(cells) * LONG_RATIO
        # Before all lags are observable, reject a moving centre in the
        # current confirmation itself. A flat trace can qualify at 2 + 5 s.
        if count < OPHIR_DRIFT_HORIZON_S + ENTRY_S:
            _, change = long_metrics(averages[::hz][-self.confirm_s:])
            if change > base + EPS:
                return True
        # Compare one-second means at several lags, not just half the
        # history. A repeating wave cancels at its period; drift remains.
        # Require at least two complete seconds of overlap and a common shift accounting for
        # >=75% of the squared differences. Project that shift over 8 s.
        max_lag = min(OPHIR_DRIFT_HORIZON_S, count-ENTRY_S) * hz
        for lag in range(ENTRY_S*hz, max_lag+1):
            changes = [averages[i+lag]-averages[i] for i in range(0, len(averages)-lag, hz)]
            shift = abs(mean(changes))
            if shift * OPHIR_DRIFT_HORIZON_S * hz <= (base + EPS) * lag:
                continue
            if shift*shift * len(changes) >= .75 * math.fsum(x*x for x in changes):
                return True
        return False

    def add_sample(self, elapsed_s, power_w, *, token="", step_w=0.):
        if not math.isfinite(elapsed_s) or not math.isfinite(power_w) or power_w <= 0:
            self.reset()
            return StabilityResult(False, math.inf, 0., 0, math.nan)
        t = elapsed_s
        if (token != self._token or (self._samples and
                not 0 < t-self._samples[-1][0] <= self.gap_s+EPS)):
            self.reset()
        self._token = token
        sample = (t, power_w)
        covered = append_window(self._samples, sample, self.confirm_s)
        if self._trend_samples is not None:
            append_window(self._trend_samples, sample, OPHIR_TREND_S)
        groups = bins(self._samples, t, ENTRY_S)
        values = groups[1]+groups[0]
        span = max(values)-min(values)
        if covered < ENTRY_S-EPS or min(map(len, groups)) < self.min_per_second:
            self._since = None
            return StabilityResult(False, span, covered, len(values), median(values))
        avg = mean(values)
        sigma = spread(values)
        # The driver supplies a calibrated watts/count value when available.
        # Slow code changes can look like a different step in every two-second
        # window. The 1500 W probe uses calibrated power instead.
        q = 0. if self.ophir_1500w else (
            step_w if math.isfinite(step_w) and step_w > 0 else observed_step(values)
        )
        if q and self._step and not math.isclose(q, self._step, rel_tol=.001):
            self.reset()
            return self.add_sample(t, power_w, token=token, step_w=step_w)
        if q:
            self._step = q
        relative = avg * LIMIT_PERCENT / 100
        limit = ophir_1500w_limit(avg) if self.ophir_1500w else max(relative, QUANTIZATION_FACTOR * q)
        rolling = self.ophir_1500w and limit > OPHIR_1500W_FLOOR_W
        shift = abs(mean(groups[1])-mean(groups[0]))
        # A finite count of adjacent codes shifts even a stationary mean.
        # Fixed allowances depend on resolution and sample count, never on the
        # observed deviation. Cap below half a code to reject a one-way step.
        samples_per_s = min(map(len, groups))
        center_limit = max(avg * CENTER_RATIO, q * min(.45, 2 / math.sqrt(samples_per_s)))
        if self.ophir_1500w:
            center_limit = limit
        # A gradual return across the previous median is not a single jump.
        jump = abs(power_w - (self._samples[-2][1] if rolling else median(values[1:])))
        # A known adjacent code still has to pass all spread and drift gates.
        jump_limit = OPHIR_1500W_JUMP_W if self.ophir_1500w else 2 * limit
        jump_exceeded = jump > jump_limit+1e-12 and not (rolling and self._repeated_ophir_tick())
        reason = ""
        drift = shift > center_limit+1e-12
        if sigma > limit+1e-12 or drift or jump_exceeded:
            if self.ophir_1500w:
                reason = "jump" if jump_exceeded else "drift" if drift else "noise"
            self._since = None
        elif self._since is None:
            self._since = t
            self._checked_seconds = 0
        duration = 0. if self._since is None else t-self._since
        count = min(self.confirm_s, int(duration+EPS))
        # Compare complete pairs aligned to the confirmation start, not hundreds
        # of overlapping partial looks. Keep longer drift history out of LIV.
        if count == self.confirm_s or (not rolling and count >= 4 and count % 2 == 0 and count != self._checked_seconds):
            self._checked_seconds = count
            if self.ophir_1500w and count == self.confirm_s:
                count = min(OPHIR_DRIFT_HORIZON_S, int(duration+EPS))
                history = bins(self._trend_samples, t, count)
            else:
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
                if self.ophir_1500w:
                    reason = ophir_window_reason(seconds, width, change, base, rolling)
                    # A wide oscillation must never mask simultaneous drift.
                    if rolling and reason != "drift" and self._ophir_sustained_drift(t):
                        reason = "drift"
                    drift = bool(reason)
                else:
                    drift = width > width_limit + 1e-12 or change > trend_limit + 1e-12
                # A failed centre check disqualifies the current window. The
                # next frame must pass all checks on its own complete window.
                # Gaps, steps and excessive short-term noise still restart it.
                if drift and not self.ophir_1500w:
                    self._since = None
        if self._since is None or drift:
            duration = 0.
        stable = duration >= self.confirm_s-EPS
        if self.ophir_1500w and not stable and not reason:
            reason = "confirming" if self._since is not None else "sampling"
        # Keep the LIV median over the confirmed interval, not the final frame.
        powers = [p for ts, p in self._samples if ts >= t-self.confirm_s-EPS] if stable else values
        return StabilityResult(stable, max(powers)-min(powers), self.confirm_s if stable else covered,
                               len(powers), median(powers), sigma/avg*100,
                               self.confirm_s if stable else duration, limit, shift, center_limit, drift, sigma, reason)
