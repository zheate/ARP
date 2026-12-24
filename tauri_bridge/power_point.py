"""Bind a reader's confirmation to the point across voltage, storage and advance."""
import math
from dataclasses import replace

from combined_test.power_plateau import maximum_gap


class PowerAdvanceBlocked(RuntimeError):
    """Never retry a rejected advance as a supply communication error."""


class PowerPoint:
    def __init__(self, reader, generation, current_a, *, ophir, interval_ms):
        self.reader = reader
        self.generation = generation
        self.current_a = current_a
        self.ophir = ophir
        self.gap = maximum_gap(ophir, interval_ms)
        self.recorded_epoch = None
        self._epoch = 0
        self._key = None
        self._received = None
        self._stamp = None

    def invalidate(self):
        self._epoch += 1
        self.reader.restart_confirmation()
        self._received = self._stamp = None

    def observe(self, reading, received, pause_id):
        key = (reading.connection_generation, reading.instrument_configuration_token, pause_id)
        stamp = reading.meter_time_s if self.ophir else reading.elapsed_s
        invalid = (reading.stability_generation != self.generation or stamp is None
                   or not math.isfinite(stamp) or not math.isfinite(reading.power_w)
                   or not 0 <= received-reading.transaction_started_monotonic_s <= self.gap
                   or (self._key is not None and key != self._key)
                   or (self._received is not None and received-self._received > self.gap)
                   or (self._stamp is not None and not 0 < stamp-self._stamp <= self.gap))
        self._key = key
        if invalid:
            self.invalidate()
            return replace(reading, stable=False, stable_duration_s=0., plateau_epoch=None)
        self._received, self._stamp = received, stamp
        if not reading.stable:
            self._epoch += 1
        return replace(reading, plateau_epoch=self._epoch if reading.stable else None)

    def live(self, reading, reader, pause_id, now, epoch=None):
        return (reader is self.reader and reader.is_ready and self._key is not None
                and self._key[2] == pause_id and self._received is not None
                and 0 <= now-self._received <= self.gap and reading is not None and reading.stable
                and reading.stability_generation == self.generation
                and reading.plateau_epoch == self._epoch and (epoch is None or epoch == self._epoch))
