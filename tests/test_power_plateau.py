"""Deterministic raw samples. No hardware, wall-clock sleeps or auto-generated ground truth."""
import math
import random
import statistics
import unittest

from combined_test.power_plateau import PowerStabilityDetector


def replay(signal, seconds=10, hz=20, **params):
    detector = PowerStabilityDetector()
    return [detector.add_sample(i/hz, signal(i), **params) for i in range(seconds*hz+1)]


class PowerPlateauTests(unittest.TestCase):
    def test_meter_specific_confirmation_and_median(self):
        for ophir, seconds in ((True, 5), (False, 8)):
            d = PowerStabilityDetector(ophir_1500w=ophir, min_per_second=5)
            end = (2+seconds)*15
            values = [82. + .01*(i%2) for i in range(end+1)]
            rows = [d.add_sample(i/15, p) for i, p in enumerate(values)]
            self.assertFalse(any(r.stable for r in rows[:-1]))
            self.assertTrue(rows[-1].stable)
            self.assertEqual(rows[-1].window_s, seconds)
            self.assertEqual(rows[-1].stable_duration_s, seconds)
            self.assertEqual(rows[-1].sample_count, seconds*15+1)
            self.assertEqual(rows[-1].median_w, statistics.median(values[-seconds*15-1:]))

    def test_ophir_1500w_floor_and_drift(self):
        def run(signal):
            detector = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
            return [detector.add_sample(i/10, signal(i)) for i in range(601)]

        for watts, limit in ((14.308, .275), (25., .275), (48.6, .5346), (50., .55),
                             (82., .902), (110., 1.21), (125., 1.375), (148., 1.628),
                             (300., 3.3), (500., 3.3)):
            result = run(lambda i: watts)[-1]
            self.assertTrue(result.stable)
            self.assertAlmostEqual(result.effective_limit_w, limit)
        alternating = run(lambda i: 14.2058+.1022*((i//20)%2))
        self.assertTrue(alternating[100].stable)
        for signal in (lambda i: 14+i*.0005, lambda i: 15-i*.0005,
                       lambda i: 14+.1022*(i//50), lambda i: 14+.3*(i%2),
                       lambda i: 14+.1022*(i%2)+i*.002):
            self.assertFalse(any(r.stable for r in run(signal)))

    def test_1500w_wider_spread_keeps_half_watt_jump_guard(self):
        d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        for i in range(451):
            p = round(80.2+.59*math.sin(2*math.pi*i/75), 1)*1.022
            r = d.add_sample(i/15, p)
            if i >= 180:
                self.assertTrue(r.stable, i)
        self.assertEqual(d.add_sample(451/15, p+.51).review_reason, "jump")
        d.reset()
        for i in range(151):
            d.add_sample(i/15, 14.)
        self.assertEqual(d.add_sample(151/15, 14.51).review_reason, "jump")

    def test_ophir_1500w_reversing_codes_across_power_ranges(self):
        for ophir, watts, expected in ((True, 48.6472, True), (True, 14.308, False),
                                       (True, 130., True), (False, 48.6472, False)):
            with self.subTest(ophir=ophir, watts=watts):
                d = PowerStabilityDetector(ophir_1500w=ophir, min_per_second=5)
                powers = [watts + (.2044 if (i//30)%2 else -.2044) for i in range(301)]
                results = [d.add_sample(i/15, p) for i, p in enumerate(powers)]
                self.assertEqual(any(r.stable for r in results), expected)
                if expected:
                    self.assertFalse(any(r.stable for r in results[:105]))
                    self.assertTrue(all(r.stable for r in results[150:]))
                    self.assertEqual(results[-1].median_w, statistics.median(powers[-76:]))
                    self.assertEqual(results[-1].sample_count, 76)

    def test_ophir_1500w_rejects_ramps_noisy_drift_and_outliers(self):
        for sign in (-1, 1):
            for oscillation in (0., .18):
                d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
                for i in range(601):
                    t = i/15
                    p = 48.6 + sign*.03*t + oscillation*math.sin(2*math.pi*t/5)
                    result = d.add_sample(t, p)
                    self.assertFalse(result.stable, (sign, oscillation, t))
            d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
            for i in range(201):
                result = d.add_sample(i/15, 48.6)
            self.assertTrue(result.stable)
            self.assertFalse(d.add_sample(201/15, 48.6 + sign*.6).stable)

    def test_ophir_1500w_gap_or_new_range_discards_both_windows(self):
        for gap, token in ((.5, "range1"), (0., "range2")):
            d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
            for i in range(240):
                d.add_sample(i/15, 48.2, token="range1")
            results = [d.add_sample(16+gap+i/15, 48.6, token=token) for i in range(106)]
            self.assertFalse(any(r.stable for r in results[:-1]))
            self.assertTrue(results[-1].stable)
            self.assertEqual(results[-1].median_w, 48.6)

    def test_ophir_1500w_six_amp_oscillation_and_slow_moving_center(self):
        from combined_test.automation import StableHoldTimer

        for period in (3., 4.5, 5., 6.5, 8.):
            for slope in (0., -.015, .015):
                with self.subTest(period=period, slope=slope):
                    d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
                    hold = StableHoldTimer(5., .25)
                    passes = []
                    for i in range(451):
                        t = i/15
                        w = 82. + slope*t + .3*math.sin(2*math.pi*t/period)
                        r = d.add_sample(t, round(w/.1022)*.1022)
                        self.assertLessEqual(r.stable_duration_s, 5.)
                        if slope:
                            self.assertFalse(r.stable, (period, slope, t))
                        if hold.observe(t, t, t, stable=r.stable) >= 5.:
                            passes.append(t)
                    self.assertEqual(bool(passes), slope == 0.)
                    if passes:
                        self.assertGreaterEqual(passes[0], 12.)

    def test_ophir_1500w_six_amp_spike_requires_fresh_window(self):
        d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
        results = [d.add_sample(i/15, 82.6 if i == 240 else 82.) for i in range(380)]
        self.assertTrue(results[239].stable)
        self.assertFalse(any(r.stable for r in results[240:315]))
        self.assertTrue(results[-1].stable)

    def test_ophir_1500w_no_cutoff_at_ten_amps_or_higher(self):
        for center in (114.77, 124.9, 125.1, 147.88, 180., 210., 240., 270., 300.):
            with self.subTest(center=center):
                d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
                for i in range(331):
                    p = center * (1 + .003 * math.sin(2*math.pi*i/75))
                    r = d.add_sample(i/15, round(p/.1022)*.1022)
                    if i >= 180:
                        self.assertTrue(r.stable)
                self.assertFalse(d.add_sample(331/15, p+1.).stable)

    def test_ophir_whole_watt_ticks_require_an_established_pair(self):
        for gain in (1., 1.022, .963):
            with self.subTest(gain=gain):
                for next_raw in (304., 305., 302.3):
                    d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5, software_gain=gain)
                    results = [d.add_sample(i/15, (302+(i//15)%2)*gain) for i in range(300)]
                    self.assertEqual(results[30].review_reason, "jump")
                    self.assertTrue(results[-1].stable)
                    self.assertEqual(results[-1].median_w, 303*gain)
                    self.assertEqual(d.add_sample(20., next_raw*gain).review_reason, "jump")

    def test_ophir_tick_history_expires_and_resets_at_breaks(self):
        for gap, token in ((.5, "a"), (0., "b"), (0., "a")):
            d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
            for i in range(300):
                d.add_sample(i/15, 302+(i//15)%2, token="a")
            # With no interruption, wait for the previous transitions to age out.
            count = 300 if token == "a" and not gap else 45
            for i in range(count):
                d.add_sample(20+gap+i/15, 303., token=token)
            self.assertEqual(d.add_sample(20+gap+count/15, 302., token=token).review_reason, "jump")

    def test_whole_watt_grid_does_not_excuse_drift_or_unrelated_jumps(self):
        for raw in (lambda i: 301+i//60, lambda i: 320-i//60,
                    lambda i: 302+2*((i//15)%2), lambda i: 302.2+(i//15)%2,
                    lambda i: 298+(i//15)%2):
            d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
            self.assertFalse(any(d.add_sample(i/15, raw(i)).stable for i in range(450)))
        for sign in (-1, 1):
            # Same two codes, but the share of time at one level grows steadily.
            d = PowerStabilityDetector(ophir_1500w=True, min_per_second=5)
            results = [d.add_sample(i/15, 302+sign*int(i%15 < i//15+1)) for i in range(210)]
            self.assertTrue(any(r.review_reason == "drift" for r in results))
            self.assertFalse(any(r.stable for r in results))

    def test_two_seconds_never_credited_as_confirmation(self):
        for hz in (5, 10, 15, 20, 100):
            results = replay(lambda i: 100., hz=hz)
            self.assertFalse(any(x.stable for x in results[:-1]))
            self.assertTrue(results[-1].stable)
            self.assertEqual(results[2*hz].stable_duration_s, 0)
            self.assertAlmostEqual(results[7*hz].stable_duration_s, 5.)
            self.assertEqual(results[-1].stable_duration_s, 8.)
            self.assertEqual(results[-1].median_w, 100.)

    def test_stable_then_break_requires_uninterrupted_confirmation(self):
        results = replay(lambda i: 101. if i == 210 else 100., seconds=22)
        self.assertTrue(results[209].stable)
        self.assertFalse(results[210].stable)
        self.assertEqual(results[210].stable_duration_s, 0)
        self.assertFalse(any(r.stable for r in results[210:410]))
        self.assertTrue(results[-1].stable)

    def test_cannot_combine_disjoint_intervals_or_keep_old_range(self):
        for interruption in (float('nan'), float('inf'), 0., -1., 102.):
            runs = replay(lambda i: interruption if i == 190 else 100., seconds=17)
            self.assertFalse(any(r.stable for r in runs))
        for stamp, token in ((9.5,''), (9.,''), (10.,''), (9.55,'next')):
            d = PowerStabilityDetector()
            for i in range(191):
                r = d.add_sample(i/20,10.)
            self.assertAlmostEqual(r.stable_duration_s, 7.5)
            self.assertEqual(d.add_sample(stamp,10.,token=token).stable_duration_s, 0.)
            for i in range(1,201):
                self.assertEqual(d.add_sample(stamp+i/20,10.,token=token).stable, i==200)

    def test_long_trend_blocks_short_window_pass_in_both_directions(self):
        for sign in (-1, 1):
            runs = replay(lambda i: 100+sign*.03*i/20, seconds=20)
            self.assertGreater(runs[100].stable_duration_s, 0)
            self.assertFalse(any(r.stable for r in runs))
            self.assertTrue(any(r.drift_exceeded for r in runs))
            self.assertTrue(all(r.two_sigma_w < r.effective_limit_w for r in runs[40:]))

    def test_center_reversal_even_with_zero_regression_slope(self):
        runs = replay(lambda i: 100+.065*math.cos(2*math.pi*i/160), seconds=24)
        self.assertFalse(any(r.stable for r in runs))

    def test_delayed_thermal_response(self):
        runs = replay(lambda i: 100-math.exp(-i/1200), seconds=20)
        self.assertFalse(any(r.stable for r in runs))

    def test_adjacent_pair_preserves_unrounded_measurements_and_scales_step(self):
        values = [(20.+(i%2)*.1)*1.022 for i in range(201)]
        result = replay(values.__getitem__)[-1]
        self.assertTrue(result.stable)
        self.assertEqual(result.median_w, statistics.median(values[-161:]))
        self.assertAlmostEqual(result.two_sigma_w, statistics.stdev(values[-40:])*2)
        self.assertAlmostEqual(result.effective_limit_w, .1022*1.5)
        self.assertGreater(result.stability_percent, .2)

    def test_pair_cannot_override_center_shift_or_out_of_range_steps(self):
        for signal in (lambda i: 20+.1*(i%2 if i < 180 else 1),
                       lambda i: 20+.1*(i%20 < int(i/20)+4),
                       lambda i: 20+5*(i%2)):
            self.assertFalse(replay(signal)[-1].stable)
        self.assertFalse(replay(lambda i: 20+.1*(i%2),step_w=.01)[-1].stable)

    def test_three_codes_online_without_dark_reference(self):
        signal = lambda i: 20+(-.1,0.,.1,0.)[i%4]
        result = replay(signal)[-1]
        self.assertTrue(result.stable)
        self.assertAlmostEqual(result.effective_limit_w, .15)
        self.assertFalse(replay(signal, step_w=.01)[-1].stable)
        self.assertFalse(replay(lambda i:signal(i)+i*.002)[-1].stable)

    def test_low_power_random_codes_and_real_drift(self):
        for codes in ((0,1), (-1,0,0,0,0,1)):
            with self.subTest(codes=codes):
                rng = random.Random(0)
                values = [10+.1*rng.choice(codes) for _ in range(2401)]
                runs = replay(values.__getitem__, seconds=120)
                self.assertTrue(any(r.stable for r in runs))
                self.assertFalse(any(r.stable for r in runs[:200]))
                moving = replay(lambda i: values[i]+i*.001, seconds=120)
                self.assertFalse(any(r.stable for r in moving))

    def test_three_code_drift_rejected_even_when_deviation_passes(self):
        def signal(i):
            # Over 10 s replace low codes with high ones, leaving the centre code.
            block, pos = divmod(i, 20)
            if pos % 2: return 20.
            return 20.1 if pos//2 < 2+block//2 else 19.9
        results = replay(signal)
        self.assertFalse(any(r.stable for r in results))
        self.assertTrue(any(r.drift_exceeded and r.two_sigma_w < r.effective_limit_w for r in results))

    def test_jitter_does_not_advance_confirmation_without_time_coverage(self):
        d = PowerStabilityDetector()
        for i in range(203):
            t = i/20 + (.007 if i%3 == 0 else 0)
            r = d.add_sample(t, 200.)
            if t < 10.007:
                self.assertFalse(r.stable)
        self.assertTrue(r.stable)

    def test_live_step_change_invalidates_confirmation(self):
        d = PowerStabilityDetector()
        for i in range(201):
            r = d.add_sample(i/20,2*(10+(.1,0,-.1,0)[i%4]))
        self.assertTrue(r.stable)
        self.assertAlmostEqual(r.effective_limit_w, .3)
        for i in range(201,246):
            r = d.add_sample(i/20,2*(10+(.01,0,-.01,0)[i%4]))
        self.assertFalse(r.stable)
        self.assertEqual(r.stable_duration_s, 0.)
        for i in range(246, 291):
            r = d.add_sample(i/20,2*(10+(.01,0,-.01,0)[i%4]))
        self.assertLess(r.effective_limit_w, .05)
        self.assertFalse(r.stable)

    def test_public_history_filters_old_private_values(self):
        from combined_test.data_browser import filter_power_metadata
        import json
        old = {"powerStability": {"drift": 1}, "stabilityLimitPercent": .2, "sn": "sample"}
        detail = {"metadata": {**old, "测试配置": json.dumps(old)}}
        filter_power_metadata(detail)
        self.assertEqual(detail["metadata"], {"sn":"sample", "测试配置": json.dumps({"sn":"sample"})})

    def test_read_loop_never_polls_range_or_credits_a_frozen_precommand_value(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from combined_test.devices import PowerMeterReaderThread
        from combined_test.models import PowerMeterSettings
        import tools.power_meter_mvp as drivers
        samples = []
        clock = [0.]
        class Meter:
            def test(self): return "OK"
            def set_wavelength(self, value): pass
            def read_power_w(self): return 20. if clock[0] < 12. else 21.
            def close(self): pass
        reader = PowerMeterReaderThread(PowerMeterSettings("SIM",976.,1.,50,5,.2,"gentec"))
        reader.expect_response(20.)
        reader.reset_stability_window()
        def capture(reading):
            samples.append(reading)
            if len(samples) == 450:
                reader.stop()
        def wait(seconds):
            clock[0] = round(clock[0]+seconds, 6)
        reader.reading.connect(capture)
        errors = []
        reader.failed.connect(errors.append)
        with (patch.object(drivers,"GentecPowerMeter",return_value=Meter()),
              patch("combined_test.devices.time",SimpleNamespace(monotonic=lambda:clock[0])),
              patch.object(reader._stop_requested,"wait",side_effect=wait)):
            reader.run()
        self.assertEqual(errors, [])
        self.assertEqual([s.elapsed_s for s in samples], [i/20 for i in range(450)])
        self.assertEqual(next(s.elapsed_s for s in samples if s.stable),22.)
