"""Ophir LIV plateau permission. All statistics use actual, pre-gain meter readings.

The adjacent-level model is for the 0.1 W interface only. It estimates whether
the *centre* is still moving. It never replaces the reported raw stability
statistics or certifies the source's optical stability. No timed-out fallback.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, replace
from itertools import accumulate
from typing import NamedTuple

ALGORITHM = "ophir-liv-plateau-v2"
STEP_W = 0.1
_DEFAULT_LIMIT = .002
MIN_SAMPLES_PER_SECOND = 5
MIN_OBSERVATION_S = 16
CONFIRM_S = 3
EARLIEST_S = MIN_OBSERVATION_S + CONFIRM_S
MAX_HISTORY_S = 120
MAX_GAP_S = 0.25
# A Juno frame at a nominal second boundary can arrive a few device
# milliseconds either side of it. Never count the same frame twice.
_BIN_TOLERANCE_S = .003
_EPS = 1e-9

# Seconds are elapsed time, never poll counts. Compare the usable history
# with a ramp ending in each trailing interval. The same timeline applies
# at every power level.
_TAILS = (16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 60, 64, 68, 76, 84)
_LOOKS = (42, 45, 48, 54, 60, 72, 84, 90, 96, 105, 111, 117, 120)
_PERIODS = (3, 4, 5, 6, 7, 8)


@dataclass(frozen=True, slots=True)
class _Second:
    mean: float
    variance: float
    count: int
    low: float
    high: float
    upper_count: int
    lower_count: int
    up: int
    down: int
    entry: int

    @classmethod
    def collect(cls, powers: list[float], previous: float | None) -> _Second:
        low, high = min(powers), max(powers)
        # Accumulate in tenths like the replay, without rounding finer inputs.
        mean = math.fsum(x * 10 for x in powers) / len(powers) / 10
        variance = math.fsum((x - mean) ** 2 for x in powers) / len(powers)
        delta = powers[0] - previous if previous is not None else 0.
        entry = int(delta > _EPS) - int(delta < -_EPS)
        up = down = 0
        for x in powers:
            if previous is not None:
                up += x - previous > _EPS
                down += previous - x > _EPS
            previous = x
        return cls(mean, variance, len(powers), low, high, powers.count(high),
                   powers.count(low), up, down, entry)


def _bounds(seconds: list[_Second]) -> tuple[float, float]:
    return min(b.low for b in seconds), max(b.high for b in seconds)


def _pair_window(seconds: list[_Second], low: float, high: float) -> list[_Second] | None:
    """Only count transitions observed within the same two adjacent codes."""
    if abs(high - low - STEP_W) > _EPS:
        return None
    start = len(seconds)
    for s in reversed(seconds):
        if (s.low not in (low, high) or s.high not in (low, high)
                or (s.low != s.high and s.lower_count + s.upper_count != s.count)):
            break
        start -= 1
    if len(seconds) - start < MIN_OBSERVATION_S:
        return None
    result = seconds[start:]
    first = result[0]
    if first.entry:
        result[0] = replace(first, up=first.up - (first.entry > 0),
                           down=first.down - (first.entry < 0), entry=0)
    return result


def _relative_slope(n: int, total: float, moment: float) -> float:
    """Least-squares slope in W/s for equally spaced one-second means."""
    return (moment - (n - 1) * total / 2) / (n * (n * n - 1) / 12)


def _span(values: list[float]) -> float:
    return max(values) - min(values)


def _level_evidence(seconds: list[_Second], two_level: bool) -> float:
    """Log likelihood advantage of a stationary level over either drift direction.

    With exactly two adjacent readings, model consecutive stays as well as
    transitions. For wider distributions require both tails to be dense.
    """
    low, high = _bounds(seconds)
    if abs(high - low - (1 if two_level else 2) * STEP_W) > _EPS:
        return -math.inf

    groups = []
    top = bottom = changes = count = 0
    for i in range(0, len(seconds), 3):
        group = seconds[i:i + 3]
        upper = sum(s.upper_count for s in group if s.high == high)
        lower = sum(s.lower_count for s in group if s.low == low)
        top += upper
        bottom += lower
        if two_level:
            up = sum(s.up for s in group)
            down = sum(s.down for s in group)
            changes += up + down
            count += sum(s.count for s in group)
            groups.append((up, down, upper - up, lower - down))
        else:
            groups.append((upper, lower, 0, 0))

    if not two_level and min(top, bottom) < 120:
        return -math.inf
    fraction = min(.999, max(.001, top / (top + bottom)))
    mixing = 1.0
    if two_level:
        mixing = min(1., max(.03, changes / (2 * fraction * (1 - fraction) * count)))

    def fit(slope: float) -> float:
        # Fit the unknown starting level under each hypothesis. Keep the
        # probabilities inside (0, 1), including at the observation endpoints.
        offsets = [(3 * i - (len(seconds) - 3) / 2) * slope for i in range(len(groups))]
        margin = abs(slope) * len(seconds) / 2 + 1e-5
        x = min(1 - margin, max(margin, fraction))
        for _ in range(5):
            gradient = curvature = 0.
            for shift, (rise, fall, stay_high, stay_low) in zip(offsets, groups):
                p = x + shift
                h = mixing / (1 - mixing * (1 - p))
                l = mixing / (1 - mixing * p)
                gradient += rise / p - fall / (1 - p) + stay_high * h - stay_low * l
                curvature += (rise / p**2 + fall / (1 - p)**2
                              + stay_high * h**2 + stay_low * l**2)
            x = min(1 - margin, max(margin, x + gradient / max(curvature, 1e-8)))
        result = 0.
        for shift, (rise, fall, stay_high, stay_low) in zip(offsets, groups):
            p = x + shift
            result += (rise * math.log(p) + fall * math.log1p(-p)
                       + stay_high * math.log1p(-mixing * (1 - p))
                       + stay_low * math.log1p(-mixing * p))
        return result

    shift = (.0006666667 if two_level else .001) / STEP_W
    return fit(0.) - max(fit(shift), fit(-shift))


class _Evidence(NamedTuple):
    candidate: bool = False
    eligible: bool = False
    confirmed: bool = False


class _History:
    """Prefix moments for evaluating every candidate ending at this second."""

    def __init__(self, seconds: list[_Second]) -> None:
        self.low, self.high = _bounds(seconds[-MIN_OBSERVATION_S:])
        # A large initial response must not mask movement within the final step.
        pair = _pair_window(seconds, self.low, self.high)
        self.two_level = pair is not None
        if pair is not None:
            seconds = pair
        self.seconds = seconds
        self.n = len(seconds)
        self.origin = seconds[0].mean
        means = [s.mean - self.origin for s in seconds]
        self.u = list(accumulate(means, initial=0.))
        self.ut = list(accumulate((i * p for i, p in enumerate(means)), initial=0.))
        self.square = list(accumulate((p * p + s.variance for p, s in zip(means, seconds)), initial=0.))
        self.sst = max(0., math.fsum(p*p for p in means) - self.u[-1]**2 / self.n)
        self.slope = _relative_slope(self.n, self.u[-1], self.ut[-1])
        self.rss = max(0., self.sst - self.slope**2 * self.n * (self.n**2 - 1) / 12)
        self.recent = self.avg(10)
        self.drift_rate = .000667 if self.two_level else .001
        self.four = self.moving(4)
        self.eight = self.moving(8)
        self.twelve = self.moving(12)

    def avg(self, width: int, end: int | None = None) -> float:
        end = self.n if end is None else end
        return self.origin + (self.u[end] - self.u[end-width]) / width

    def moving(self, width: int) -> list[float]:
        return [(b - a) / width for a, b in zip(self.u, self.u[width:])]

    def fit(self, w: int) -> tuple[float, float]:
        k = self.n - w
        total = self.u[-1] - self.u[k]
        slope = _relative_slope(w, total, self.ut[-1] - self.ut[k] - k * total)
        var = (self.square[-1] - self.square[k] - total**2/w)/w
        return slope, max(0., var - slope**2 * (w*w - 1) / 12)

    def local_ok(self, limit: float, gain: float) -> bool:
        if self.recent <= .4:
            return False
        if self.high - self.low <= STEP_W + _EPS and not self.two_level:
            return False
        if self.two_level:
            def counts(w: int) -> tuple[int, int]:
                return sum(s.up for s in self.seconds[-w:]), sum(s.down for s in self.seconds[-w:])
            up, down = counts(MIN_OBSERVATION_S)
            if min(up, down) < 2 and not (
                self.n >= 32 and up + down >= 2 and min(counts(32)) >= 3
            ):
                return False
        last = self.seconds[-3:]
        avg = self.avg(3)
        variance = math.fsum(s.count * (s.variance + (s.mean-avg)**2) for s in last)
        count = sum(s.count for s in last)
        sigma2 = 2 * math.sqrt(variance / (count - 1))
        # The sample 2-sigma of a balanced pair can exceed one step by the
        # Bessel correction. Only verified bidirectional pairs get this
        # allowance. Keep the absolute caps and any stricter operator limit.
        step = STEP_W if self.two_level and limit >= _DEFAULT_LIMIT else 0.
        spread = max(limit * self.recent, step * math.sqrt(count / (count - 1)))
        drift = max(limit/2 * self.recent, step)
        return (
            sigma2 <= min(spread, .5/gain) + _EPS
            and abs(self.fit(10)[0])*10 <= min(drift, .2/gain) + _EPS
            and _span(self.moving(2)[-9:]) <= min(drift, .3/gain) + _EPS
        )

    def ramp(self, k: int) -> tuple[float, float, float]:
        """Fit a continuous ramp followed by a plateau, versus one straight line."""
        total = k*(k+1)/2
        x2 = k*(k+1)*(2*k+1)/6 - total**2/self.n
        xy = self.ut[k] - self.u[k]*k + total*self.u[-1]/self.n
        earlier = xy / x2
        loss = max(0., self.sst - xy*earlier)
        return earlier, loss, self.rss-loss

    def check(self, w: int, *, continuing: bool = False) -> _Evidence:
        """Evaluate the full prefix or a trailing interval after a possible knee."""
        k = self.n - w
        seconds = self.seconds[k:]
        changes = sum(s.up + s.down for s in seconds)
        if self.two_level and changes < 6:
            return _Evidence()

        beta, var = self.fit(w)
        rate = abs(beta)
        count = sum(s.count for s in seconds)
        # Allow for repeated levels. This is a working noise model for the
        # trial, not an uncertainty estimate for the laser.
        dependence = min(15., max(1., 4*var*count / (max(1, changes)*STEP_W**2) - 1))
        correlated = self.two_level and dependence > 2
        noise = (max(var, .0016)*dependence if self.two_level else max(var, .004)) * w/count
        part = w//4
        bend = abs(self.avg(part, k+part) + self.avg(part) - 2*self.avg(w-2*part, self.n-part))
        bend /= math.sqrt((2/part + 4/(w-2*part))*noise)
        amp = _span(self.four[k:])
        box = _span(self.twelve[k:])
        if (bend > 3.2 or amp > (.101 if self.two_level else .19) + _EPS
                or box > ((.078 if correlated else .036) if self.two_level else .17) + _EPS):
            return _Evidence()

        regular = amp < _EPS and changes >= 6
        if regular and self.two_level:
            rate = 0.
        residual = noise
        if not k:
            if self.two_level:
                balance = min(1., max(0., (self.avg(w)-self.low)/STEP_W))
                scale = min(14., (1+abs(2*balance-1))*count / max(changes, 1)-1)
                residual = max(var, .0025) * (scale if correlated else 1) * w/count
            else:
                residual = .005*w/count
        se = math.sqrt((.000012 if regular else residual) / (w*(w*w-1)/12))
        tau = self.drift_rate
        if not k:
            return self.initial(rate, se, correlated, regular, changes, residual, continuing)

        earlier, loss, improvement = self.ramp(k)
        uncertainty = max(noise, loss/(self.n-2))
        gain = improvement / uncertainty
        x2 = k*(k+1)*(2*k+1)/6 - (k*(k+1)/2)**2/self.n
        drop = (abs(earlier)-tau)*math.sqrt(x2/uncertainty)
        if not self.two_level:
            # Exclude a fast initial rise hiding slower motion in the tail.
            guard = 2.2 if gain > 25 and abs(earlier) > 1.5*tau else 2.95
            response = (gain > 9 and abs(earlier) >= 3.5*tau and abs(earlier)*k >= .2
                        and k >= 12 and rate + guard*se <= tau and rate <= .55*tau
                        and (drop >= 4. or (w >= 40 and gain > 17)))
            recurring = regular and w >= 24 and k >= 8 and rate < .0003
            late = w >= 56 and k >= 14 and gain > 6 and rate + 4.2*se <= tau
            trim = 3*w//4
            margin = 4.1*math.sqrt(max(noise, .0046*w/count)/(trim*(trim*trim-1)/12))
            rest = w >= 52 and rate+4.1*se <= tau and abs(self.fit(trim)[0])+margin <= tau
            return _Evidence((response or recurring or late) and (regular or rest))

        direction = 1 if earlier >= 0 else -1
        change = direction*(self.eight[-1]-self.eight[-9])

        def toward(value: float) -> float:
            portion = (value - self.low) / STEP_W
            return portion if direction > 0 else 1-portion

        recent = toward(self.avg(30)) if self.n >= 30 else 0.
        if not correlated:
            # After a reversal the best-looking flat fit can straddle the turn.
            # Compare the last eight seconds with the previous extreme as well.
            best = max(self.eight[k:]) if direction > 0 else min(self.eight[k:])
            if (best-self.eight[-1])*direction > .010+_EPS or (self.n < 70 and recent <= .76):
                return _Evidence()
            clear = gain >= 20 and abs(earlier) >= 1.5*tau and k >= 16
            masked = gain >= 12 and rate+3.75*se <= tau and rate < .45*tau
            normal = ((clear or masked) and rate+2.75*se <= tau and rate <= .45*tau
                      and drop >= 3.7 and bend < 1.8 and change >= -.0075 and w >= 36)
            quick = (clear and gain >= 30 and drop >= 5 and w >= 28 and rate+2.65*se <= tau
                     and bend < 1.65 and change >= -.005 and box < .014 and amp < .030)
            dense = (clear and gain >= 40 and drop >= 5 and w >= 24 and rate <= tau*.65
                     and bend < 1.65 and change >= -.004 and box < .013 and amp < .028 and recent > .78)
            return _Evidence(normal or quick or dense)

        # Slowly switching adjacent levels. Compare the constrained continuing
        # trajectory with the fitted plateau, using only data through now.
        progress = (self.avg(self.n) - self.low) / STEP_W
        off = max(.5*self.n*tau/STEP_W - min(progress, 1-progress), 0.)
        gap = (improvement + max(0., tau-abs(self.slope))**2*self.n*(self.n**2-1)/12
               + self.n*STEP_W**2*off**2)/(2*max(.00025, self.rss/(self.n-2)))
        plateau = (abs(earlier) > tau*1.15 and gain >= 2.5 and rate <= .0005 and rate+1.8*se <= .001
                   and gap >= 12 and w >= 28 and self.n >= 65 and drop > 1.)
        if self.n >= 69:
            prior = toward(self.avg(44, self.n-25))
            near_edge = (0 < prior < 1 and prior + .006667*47 > 1.112 and rate + 2.1*se <= .00092
                         and rate <= .00048 and gain > 3 and drop > 1.5)
            # Midpoints of the 44 s and 30 s intervals are 47 and 15 s back.
            projected = prior + tau*47/STEP_W - 1
            shifted = (projected > .04 and projected+recent+tau*15/STEP_W-1 > .113
                       and k >= 16 and prior <= 1 and recent <= 1 and rate < tau
                       and earlier*beta < 1.65*tau*tau and drop > .5 and w >= 28)
            plateau |= near_edge or shifted
        start, stop = self.n//3, self.n*11//12
        projected_mid = toward(self.avg(stop-start, stop)) + tau*(self.n-(start+stop)/2)/STEP_W
        settled = (projected_mid >= 1.063 and drop > 0 and w >= 32 and rate < tau*.86
                   and change >= -.025 and self.n >= 64 and 0 <= progress <= 1
                   and bend <= 2.8 and recent >= .66 and gain > .75)
        safe_tail = (w >= 32 and rate < .0006 and bend < 2.8 and amp <= .10+_EPS
                     and change >= -.025 and recent > .67 and drop > 0 and gain > .75)
        return _Evidence(plateau or settled, safe_tail, settled)

    def initial(self, rate: float, se: float, correlated: bool, regular: bool, changes: int,
                noise: float, continuing: bool) -> _Evidence:
        tau = self.drift_rate
        n = self.n
        guard = (3.10 if correlated else 3.8) if self.two_level else 4.1
        bound = (.00032 if correlated else .00030) if self.two_level else .45*tau
        # Compare centred means directly. Adding the full DC level to each
        # first loses precision right at the 0.016 W decision boundary.
        third = n // 3
        shift = abs((self.u[-1] - self.u[n-third])/third - self.u[third]/third)
        prior = rate+guard*se <= tau and rate <= bound and (not correlated or shift <= .016)
        direct = prior and (regular or correlated)
        complete = False
        if n in _LOOKS and (self.two_level or n <= 60):
            threshold = max(4.8, 9.5-max(0, n-106)*.315) if correlated else (7.25 if self.two_level else 8.)
            complete = (rate <= .51*tau and (not correlated or shift < .04)
                        and _level_evidence(self.seconds, self.two_level) >= threshold)
        if not self.two_level:
            gain = (.5*tau-rate)*tau*n*(n*n-1)/12/noise
            complete |= gain >= 11 and rate <= .32*tau
        elif changes >= 6 and rate <= tau*1.5:
            complete |= any(n >= 3*period and _span(self.moving(period)) <= _EPS for period in _PERIODS)
        check = regular or n % 3 == 0
        eligible = rate <= .60*tau
        # A scheduled decision must survive local trend checks in between looks.
        if continuing and n not in _LOOKS:
            complete |= eligible
            check = True
        return _Evidence(direct or (regular and complete), eligible,
                         complete and check and not (prior and correlated))


class OphirPlateauDetector:
    """Causal, per-setpoint detector for automatic LIV only. Feed every frame."""

    def __init__(self, *, gain: float = 1., limit_percent: float = .2) -> None:
        if not math.isfinite(gain) or gain <= 0.:
            raise ValueError("Ophir 软件增益必须为有限正数")
        if not math.isfinite(limit_percent) or limit_percent <= 0.:
            raise ValueError("Ophir 稳定度限值必须为有限正数")
        self.gain = gain
        self.limit = min(_DEFAULT_LIMIT, limit_percent / 100.)
        self.epoch = 0
        self.reset()

    def reset(self) -> None:
        self._seconds: deque[_Second] = deque(maxlen=MAX_HISTORY_S)
        self._frames: list[float] = []
        self._previous: float | None = None
        self._start: float | None = None
        self._last_time: float | None = None
        self._continuity: dict[int, int] = {}
        self._candidate_seconds = 0
        self._from_look = False
        self._two_level = False
        self._bounds: tuple[float, float] | None = None
        self.elapsed = 0
        self.stable = False
        self.epoch += 1

    def _finish_second(self) -> None:
        self._seconds.append(_Second.collect(self._frames, self._previous))
        self._previous = self._frames[-1]
        self._frames.clear()
        self.elapsed += 1
        if self.elapsed < MIN_OBSERVATION_S:
            return

        history = _History(list(self._seconds))
        # Changing the observed range invalidates confirmation in progress.
        if self._two_level != history.two_level:
            self._continuity.clear()
            self._candidate_seconds = 0
            self._from_look = False
            self._two_level = history.two_level
        evidence = {}
        if history.local_ok(self.limit, self.gain):
            evidence[0] = history.check(history.n, continuing=self._from_look)
            for width in _TAILS:
                if width > history.n - 6:
                    break
                evidence[width] = history.check(width)
        self._continuity = {
            k: self._continuity.get(k, 0) + 1 for k, ev in evidence.items() if ev.eligible
        }
        self._candidate_seconds = (
            self._candidate_seconds + 1 if any(ev.candidate for ev in evidence.values()) else 0
        )
        ready = {k for k, ev in evidence.items()
                 if ev.confirmed and self._continuity.get(k, 0) > CONFIRM_S}
        self._from_look = 0 in ready
        stable = bool(ready) or self._candidate_seconds > CONFIRM_S
        if stable and not self.stable:
            self.epoch += 1
            margin = max(STEP_W, min(.5/self.gain, self.limit*history.recent))
            self._bounds = (max(history.low, history.recent-margin),
                            min(history.high, history.recent+margin))
        self.stable = stable

    def add_sample(self, timestamp_s: float, raw_w: float) -> bool:
        """Close real one-second bins without synthesizing or repeating samples."""
        if not math.isfinite(timestamp_s) or not math.isfinite(raw_w) or raw_w <= 0.:
            self.reset()
            return False
        if self._last_time is not None and not 0 < timestamp_s-self._last_time <= MAX_GAP_S:
            self.reset()
        if self._start is None:
            self._start = timestamp_s
        self._last_time = timestamp_s
        if timestamp_s-self._start + _BIN_TOLERANCE_S >= self.elapsed+1:
            if len(self._frames) < MIN_SAMPLES_PER_SECOND:
                self.reset()
                self._start = self._last_time = timestamp_s
            else:
                self._finish_second()
        # Trip immediately, not at the next second, while the worker reads
        # voltage, persists a point or waits for the next supply command slot.
        if self.stable and self._bounds is not None:
            low, high = self._bounds
            if raw_w < low-_EPS or raw_w > high+_EPS:
                # This frame invalidates the old plateau. Start the next
                # observation on the following frame, as on a setpoint reset.
                self.reset()
                return False
        self._frames.append(raw_w)
        return self.stable
