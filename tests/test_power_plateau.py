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
