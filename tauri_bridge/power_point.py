"""Bind a reader's confirmation to the point across voltage, storage and advance."""
import math
from dataclasses import replace

from combined_test.power_plateau import EPS, OPHIR_1500W_CONFIRM_S, maximum_gap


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
        self.reconfirm_deadline = None
        self._last_interruption = -1
        self._protected_epoch = -1
        self._protected_stamp = None
        self._protected_reason = None
        self._swing_started = None
        self._epoch = 0
        self._hold_break_epoch = 0
        self._key = None
        self._received = None
        self._stamp = None

    def invalidate(self):
        # Revoke all earlier plateaus, including one being written to disk.
        self._last_interruption = self._epoch
        self._epoch += 1
        self._hold_break_epoch = self._epoch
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
        if self.ophir and (not reading.ophir_1500w or reading.power_w <= 0):
            self._last_interruption = self._epoch
        if not reading.stable:
            self._epoch += 1
            if not (self.ophir and reading.ophir_1500w and reading.review_reason == "swing" and reading.power_w > 0):
                self._hold_break_epoch = self._epoch
            if self.ophir and reading.ophir_1500w:
                reason = reading.review_reason
                if reason == "sampling":
                    self._last_interruption = self._epoch
                elif reason == "swing":
                    if self._swing_started is None:
                        self._swing_started = stamp
                elif reason != "confirming":
                    # Latch even during the save. A subsequent ordinary swing
                    # must never shorten a protection-driven requalification.
                    self._protected_epoch = self._epoch
                    self._protected_stamp = stamp
                    if reason == "jump" or self._protected_reason != "jump":
                        self._protected_reason = reason if reason in ("drift", "jump") else "noise"
        else:
            self._swing_started = None
            if self._protected_stamp is not None and stamp - self._protected_stamp >= OPHIR_1500W_CONFIRM_S - EPS:
                self._protected_reason = None
        return replace(reading, plateau_epoch=self._epoch if reading.stable else None)

    def _fresh(self, reading, reader, pause_id, now):
        return (reader is self.reader and reader.is_ready and self._key is not None
                and self._key[2] == pause_id and self._received is not None
                and 0 <= now-self._received <= self.gap and reading is not None
                and reading.stability_generation == self.generation)

    def only_swings_since(self, epoch):
        # Every frame is observed here, including changes between automatic
        # worker polls. A harder failure cannot be hidden by a later swing.
        return self.ophir and epoch is not None and self._hold_break_epoch <= epoch < self._epoch

    def holding_swing(self, epoch, reading, reader, pause_id, now):
        return (self.only_swings_since(epoch) and self._fresh(reading, reader, pause_id, now)
                and reading.ophir_1500w and not reading.stable and reading.review_reason == "swing")

    def can_reconfirm(self, reading, reader, pause_id, now):
        # A fresh frame after a gap must never hide a broken acquisition.
        return (self.ophir and self.reconfirm_deadline is not None
                and self.recorded_epoch is not None and self._last_interruption < self.recorded_epoch
                and self._epoch > self.recorded_epoch
                and self._fresh(reading, reader, pause_id, now)
                and reading.ophir_1500w and math.isfinite(reading.power_w) and reading.power_w > 0)

    def live(self, reading, reader, pause_id, now, epoch=None):
        return (self._fresh(reading, reader, pause_id, now) and reading.stable
                and reading.plateau_epoch == self._epoch and (epoch is None or epoch == self._epoch))

    def review_progress(self, reading, reader, pause_id, now):
        """Use the same live evidence for the write gate and its UI."""
        if self.live(reading, reader, pause_id, now, self.recorded_epoch):
            return "ready", 0., None
        if not self.can_reconfirm(reading, reader, pause_id, now):
            return "interrupted", 0., None
        if self._protected_epoch > self.recorded_epoch and self._protected_stamp is not None:
            elapsed = self._stamp - self._protected_stamp
            if not reading.stable and reading.review_reason == "confirming":
                elapsed = min(elapsed, reading.stable_duration_s)
            if elapsed < OPHIR_1500W_CONFIRM_S - EPS:
                return self._protected_reason or "noise", max(0., elapsed), OPHIR_1500W_CONFIRM_S
        if self.live(reading, reader, pause_id, now):
            return "ready", 0., None
        if reading.review_reason == "swing" and self._swing_started is not None:
            return "swing", self._stamp - self._swing_started, None
        return "noise", reading.stable_duration_s, OPHIR_1500W_CONFIRM_S
