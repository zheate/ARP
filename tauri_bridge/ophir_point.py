"""Bind one automatic Ophir measurement to its reader, setpoint and live frames."""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

from combined_test.models import PowerMeterReading
from combined_test.ophir_stability import MAX_GAP_S, OphirPlateauDetector


class OphirAdvanceBlocked(RuntimeError):
    """Never retry a rejected advance as a supply communication error."""


class OphirPoint:
    def __init__(self, reader: Any, generation: int, current_a: float, *,
                 gain: float, limit_percent: float, window_s: float) -> None:
        self.reader = reader
        self.generation = generation
        self.current_a = current_a
        self.window_s = window_s
        self.detector = OphirPlateauDetector(gain=gain, limit_percent=limit_percent)
        self.recorded_epoch: int | None = None
        self._last_frame: tuple[int, str, int] | None = None
        self._received: float | None = None

    def observe(self, reading: PowerMeterReading, received: float, pause_id: int) -> PowerMeterReading:
        detector = self.detector
        key = (reading.connection_generation, reading.instrument_configuration_token, pause_id)
        if key != self._last_frame or self._received is None or received - self._received > MAX_GAP_S:
            detector.reset()
        self._last_frame = key
        self._received = received
        sample_time = reading.meter_time_s
        if (sample_time is None or reading.stability_generation != self.generation
                or not math.isfinite(reading.power_w)
                or not math.isfinite(reading.elapsed_s)
                or not 0 <= received - reading.transaction_started_monotonic_s <= MAX_GAP_S):
            detector.reset()
            stable = False
        else:
            stable = detector.add_sample(sample_time, reading.raw_power_w)

        # Preserve the normal calibrated window, median and unfiltered 2-sigma
        # diagnostics. The plateau decision replaces the learned jump bypass.
        stable = (stable and reading.stable_window_s + 1e-9 >= self.window_s
                  and math.isfinite(reading.stable_median_w)
                  and math.isfinite(reading.stability_percent))
        if stable and detector.limit < .002:
            # A stricter operator limit must never be widened by the trial.
            bound = reading.stability_limit_w
            stable = (reading.stability_two_sigma_w <= bound and reading.stability_drift_w <= bound)
        if detector.stable and not stable:
            # A lost calibrated window must also revoke the voltage/advance epoch.
            detector.reset()
        return replace(
            reading, stable=stable, ophir_plateau_epoch=detector.epoch if stable else None,
            stable_duration_s=self.window_s if stable else 0.,
        )

    def live(self, reading: PowerMeterReading | None, reader: Any, pause_id: int, now: float,
             epoch: int | None = None) -> bool:
        return bool(
            reader is self.reader and reader.is_ready
            and self._last_frame is not None and self._last_frame[2] == pause_id
            and self._received is not None and 0 <= now - self._received <= MAX_GAP_S
            and reading is not None and reading.stable
            and reading.stability_generation == self.generation
            and self.detector.stable and reading.ophir_plateau_epoch == self.detector.epoch
            and (epoch is None or reading.ophir_plateau_epoch == epoch)
        )
