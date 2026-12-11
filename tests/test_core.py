import math
import random
import statistics
import unittest

from combined_test.core import (
    CombinedMeasurement,
    PowerStabilityDetector,
    WavelengthStabilityDetector,
    build_set_current_command,
    decode_i2c_value,
    record_to_row,
    spectrum_curve_to_rows,
)


class PowerStabilityDetectorTests(unittest.TestCase):
    def test_qualifying_duration_tracks_samples_then_resets_on_excursion(self) -> None:
        detector = PowerStabilityDetector(10.0, 0.2, absolute_span_limit_w=0.1)
        for elapsed in (0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.3):
            result = detector.add_sample(elapsed, 1.3)
        self.assertFalse(result.stable)
        self.assertAlmostEqual(result.stable_duration_s, 6.3)
        result = detector.add_sample(7.0, 1.41)
        self.assertFalse(result.stable)
        self.assertEqual(result.stable_duration_s, 0.0)
        result = detector.add_sample(8.0, 1.41)
        self.assertEqual(result.stable_duration_s, 1.0)
        for elapsed in range(9, 18):
            result = detector.add_sample(float(elapsed), 1.41)
        self.assertTrue(result.stable)
        self.assertEqual(result.stable_duration_s, 10.0)

    def test_qualifying_duration_does_not_count_sampling_gaps_or_old_clocks(self) -> None:
        detector = PowerStabilityDetector(10.0, 0.2, absolute_span_limit_w=0.1)
        for elapsed in (0.0, 1.0, 2.0, 8.0, 9.0):
            result = detector.add_sample(elapsed, 1.3)
        self.assertEqual(result.stable_duration_s, 1.0)
        self.assertEqual(detector.add_sample(0.0, 1.3).stable_duration_s, 0.0)
        self.assertEqual(detector.add_sample(1.0, 1.3).stable_duration_s, 1.0)
        self.assertEqual(detector.add_sample(2.0, math.nan).stable_duration_s, 0.0)
        self.assertEqual(detector.add_sample(3.0, 1.3).stable_duration_s, 0.0)

    def test_relative_duration_uses_relative_limit_and_actual_sample_time(self) -> None:
        detector = PowerStabilityDetector(5.0, 0.2)
        for elapsed in (0.0, 1.0, 2.0, 3.0, 4.2):
            result = detector.add_sample(elapsed, 10.0)
        self.assertAlmostEqual(result.stable_duration_s, 4.2)
        self.assertFalse(result.stable)
        self.assertEqual(detector.add_sample(4.3, 12.0).stable_duration_s, 0.0)

    def test_duration_does_not_dilute_a_recent_excursion_with_older_samples(self) -> None:
        detector = PowerStabilityDetector(5.0, 0.2)
        for i in range(40):
            detector.add_sample(i / 10, 100.0)
        self.assertEqual(detector.add_sample(4.0, 100.4).stable_duration_s, 0.0)
        self.assertAlmostEqual(detector.add_sample(4.1, 100.4).stable_duration_s, 0.1)

    def test_qualifying_duration_does_not_grow_back_across_an_earlier_step(self) -> None:
        detector = PowerStabilityDetector(10.0, 0.2)
        for i in range(40):
            detector.add_sample(i / 10, 100.0)
        for i in range(40, 66):
            result = detector.add_sample(i / 10, 100.4)
        self.assertFalse(result.stable)
        self.assertAlmostEqual(result.stable_duration_s, 2.5)

    def test_qualifying_duration_does_not_reset_on_two_sample_noise(self) -> None:
        detector = PowerStabilityDetector(5.0, 0.2)
        rng = random.Random(13)
        powers = [rng.gauss(10.0, 0.008) for _ in range(51)]
        relative_two_sigma = 200 * statistics.stdev(powers) / statistics.mean(powers)
        self.assertGreater(relative_two_sigma, 0.15)
        self.assertLess(relative_two_sigma, 0.17)
        detector.add_sample(0, powers[0])
        for i, power in enumerate(powers[1:], 1):
            with self.subTest(sample=i):
                result = detector.add_sample(i / 10, power)
                self.assertGreater(result.stable_duration_s, 0.0)
                self.assertEqual(result.stable, i == 50)

    def test_qualifying_duration_stops_at_a_persistently_unstable_suffix(self) -> None:
        detector = PowerStabilityDetector(5.0, 0.2)
        for i in range(20):
            detector.add_sample(i / 10, 10.0)
        for i in range(20, 51):
            result = detector.add_sample(i / 10, 10.0 + (i % 2) * 0.024)
        self.assertFalse(result.stable)
        self.assertLess(result.stable_duration_s, 0.4)

    def test_noise_progress_requires_two_round_trips_in_the_contiguous_trace(self) -> None:
        detector = PowerStabilityDetector(5.0, 0.2, noise_jump_w=0.1)
        for i in range(50):
            result = detector.add_sample(i / 10, 1.0 + (i % 2) * 0.1)
            self.assertFalse(result.stable)
            self.assertAlmostEqual(result.stable_duration_s, i / 10 if i >= 4 else 0)
        self.assertTrue(detector.add_sample(5.0, 1.0).stable)
        self.assertEqual(detector.add_sample(8.0, 1.1).stable_duration_s, 0.0)
        self.assertEqual(detector.add_sample(8.1, 1.0).stable_duration_s, 0.0)
        self.assertEqual(detector.add_sample(8.2, 1.1).stable_duration_s, 0.0)
        self.assertEqual(detector.add_sample(8.3, 1.0).stable_duration_s, 0.0)
        self.assertAlmostEqual(detector.add_sample(8.4, 1.1).stable_duration_s, 0.4)

    def test_dark_and_substep_mean_noise_are_not_exempt(self) -> None:
        for low in (-0.03, 0.0, 0.03):
            with self.subTest(low=low):
                detector = PowerStabilityDetector(5.0, 0.2, noise_jump_w=0.104)
                for i in range(51):
                    result = detector.add_sample(i / 10, low + (i % 2) * 0.104)
                    self.assertFalse(result.stable)
                    self.assertEqual(result.stable_duration_s, 0.0)

    def test_single_long_square_step_is_not_exempt(self) -> None:
        detector = PowerStabilityDetector(5.0, 0.2, noise_jump_w=0.104)
        for i, power in enumerate([10.0] * 15 + [10.104] * 20 + [10.0] * 16):
            result = detector.add_sample(i / 10, power)
            if i in (15, 35):
                self.assertEqual(result.stable_duration_s, 0.0)
        self.assertFalse(result.stable)
        self.assertAlmostEqual(result.stable_duration_s, 1.5)

    def test_balanced_multilevel_jumps_are_not_exempt(self) -> None:
        for direction in (-1, 1):
            with self.subTest(direction=direction):
                detector = PowerStabilityDetector(4.0, 0.2, noise_jump_w=0.1)
                raw = PowerStabilityDetector(4.0, 0.2)
                for t, level in enumerate((0, 1, 2, 1, 0)):
                    power = 1.0 + direction * level * 0.1
                    result = detector.add_sample(t, power)
                    baseline = raw.add_sample(t, power)
                self.assertFalse(result.stable)
                self.assertEqual(result, baseline)

    def test_historical_span_argument_does_not_override_relative_limits(self) -> None:
        detector = PowerStabilityDetector(
            window_s=5.0,
            stability_limit_percent=0.2,
            absolute_span_limit_w=0.2,
        )

        for elapsed_s, power_w in enumerate((1.0, 1.2, 1.0, 1.2, 1.0, 1.2)):
            result = detector.add_sample(float(elapsed_s), power_w)

        self.assertFalse(result.stable)
        self.assertAlmostEqual(result.span_w, 0.2)

        result = detector.add_sample(6.0, 1.21)

        self.assertFalse(result.stable)
        self.assertGreater(result.span_w, 0.2)

    def test_requires_enough_time_before_reporting_stable(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)

        self.assertFalse(detector.add_sample(0.0, 10.00).stable)
        self.assertFalse(detector.add_sample(1.0, 10.01).stable)
        result = detector.add_sample(2.0, 10.02)

        self.assertFalse(result.stable)
        self.assertEqual(result.sample_count, 3)
        self.assertTrue(math.isnan(result.stability_percent))

    def test_uses_coherent_two_sigma_over_mean_definition(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)

        values = (99.9, 100.1, 100.0, 99.9, 100.1)
        for elapsed_s, power_w in zip((0.0, 0.75, 1.5, 2.25, 3.0), values):
            result = detector.add_sample(elapsed_s, power_w)

        self.assertTrue(result.stable)
        mean_w = sum(values) / len(values)
        sample_sigma = math.sqrt(sum((value - mean_w) ** 2 for value in values) / (len(values) - 1))
        self.assertAlmostEqual(result.stability_percent, 2 * sample_sigma / mean_w * 100)

    def test_remains_waiting_before_the_exact_window_boundary(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)

        detector.add_sample(0.0, 10.00)
        detector.add_sample(0.75, 10.00)
        detector.add_sample(1.5, 10.00)
        detector.add_sample(2.25, 10.00)
        result = detector.add_sample(2.95, 10.00)

        self.assertFalse(result.stable)
        self.assertAlmostEqual(result.window_s, 2.95)
        result = detector.add_sample(3.0, 10.00)
        self.assertTrue(result.stable)

    def test_reports_stable_when_poll_jitter_would_otherwise_leave_coverage_at_2_99_seconds(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)

        for elapsed_s in (0.0, 0.299, 0.598, 0.897, 1.196, 1.495, 1.794, 2.093, 2.392, 2.691, 2.990):
            result = detector.add_sample(elapsed_s, 10.00)

        self.assertFalse(result.stable)
        result = detector.add_sample(3.289, 10.00)

        self.assertTrue(result.stable)
        self.assertGreaterEqual(result.window_s, 3.0)
        self.assertAlmostEqual(result.stability_percent, 0.0)

    def test_reports_unstable_when_stability_percent_exceeds_limit(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)

        values = (99.7, 100.3, 99.7, 100.3, 100.0)
        for elapsed_s, power_w in zip((0.0, 0.75, 1.5, 2.25, 3.0), values):
            result = detector.add_sample(elapsed_s, power_w)

        self.assertFalse(result.stable)
        self.assertGreater(result.stability_percent, 0.2)

    def test_requires_enough_samples_to_prove_stability(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)

        detector.add_sample(0.0, 10.00)
        result = detector.add_sample(3.0, 10.00)

        self.assertFalse(result.stable)
        self.assertEqual(result.sample_count, 2)

    def test_rejects_a_long_sampling_gap(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)
        for elapsed_s in (0.0, 0.1, 0.2, 0.3, 3.0, 3.1):
            result = detector.add_sample(elapsed_s, 10.00)

        self.assertFalse(result.stable)

    def test_non_positive_mean_never_reports_stable(self) -> None:
        for power in (-1.0, 0.0):
            detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)
            for elapsed_s in (0.0, 0.75, 1.5, 2.25, 3.0):
                result = detector.add_sample(elapsed_s, power)
            self.assertFalse(result.stable)
            self.assertTrue(math.isinf(result.stability_percent))
            self.assertTrue(math.isnan(result.effective_limit_w))
            self.assertTrue(math.isnan(result.drift_limit_w))
            self.assertFalse(result.drift_exceeded)

    def test_non_finite_reading_never_reports_stable(self) -> None:
        detector = PowerStabilityDetector(window_s=3.0, stability_limit_percent=0.2)
        for elapsed_s in (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0):
            result = detector.add_sample(elapsed_s, 10.00)
        self.assertTrue(result.stable)

        result = detector.add_sample(3.1, math.nan)
        self.assertFalse(result.stable)
        self.assertTrue(math.isinf(result.span_w))
        self.assertEqual(result.sample_count, 0)

        result = detector.add_sample(3.2, 10.00)
        self.assertFalse(result.stable)
        self.assertEqual(result.sample_count, 1)


class WavelengthStabilityDetectorTests(unittest.TestCase):
    def test_window_margin_accepts_only_roundoff_for_both_detectors(self) -> None:
        for detector in (WavelengthStabilityDetector(3, 0.2), PowerStabilityDetector(3, 0.2)):
            for elapsed in (0, 0.75, 1.5, 2.25, 2.95, 2.99):
                self.assertFalse(detector.add_sample(elapsed, 976).stable)
            result = detector.add_sample(math.nextafter(3.0, 0.0), 976)
            self.assertTrue(result.stable)
            self.assertLess(result.window_s, 3.0)

    def test_uses_absolute_nm_window_rule(self) -> None:
        detector = WavelengthStabilityDetector(window_s=3.0, tolerance=0.2)
        for elapsed_s, wavelength_nm in zip(
            (0.0, 0.75, 1.5, 2.25, 3.0),
            (976.00, 976.02, 976.04, 976.02, 976.00),
        ):
            result = detector.add_sample(elapsed_s, wavelength_nm)
        self.assertTrue(result.stable)
        self.assertAlmostEqual(result.span_w, 0.04)

    def test_retains_absolute_rule_exit_hysteresis(self) -> None:
        detector = WavelengthStabilityDetector(window_s=3.0, tolerance=0.2)
        values = (976.00, 976.04, 976.16, 976.20, 976.04, 976.00, 976.00)
        for elapsed_s, wavelength_nm in zip(
            (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0), values
        ):
            result = detector.add_sample(elapsed_s, wavelength_nm)
        self.assertTrue(result.stable)
        self.assertTrue(detector.add_sample(3.1, 976.24).stable)
        self.assertFalse(detector.add_sample(3.2, 976.31).stable)


class I2CHelperTests(unittest.TestCase):
    def test_builds_set_current_command(self) -> None:
        self.assertEqual(build_set_current_command(12), [0xB4, 0xFF, 0x0C, 0x00])

    def test_builds_set_current_command_with_decimal_current(self) -> None:
        self.assertEqual(build_set_current_command(3.5), [0xB4, 0xFF, 0x03, 0x32])

    def test_rejects_current_out_of_range(self) -> None:
        with self.assertRaises(ValueError):
            build_set_current_command(21)

    def test_decodes_i2c_integer_and_decimal_bytes(self) -> None:
        decoded = decode_i2c_value([0xB4, 0x8B, 12, 34])

        self.assertAlmostEqual(decoded, 12.34)


class RecordFormattingTests(unittest.TestCase):
    def test_record_to_row_formats_fixed_columns(self) -> None:
        measurement = CombinedMeasurement(
            elapsed_s=4.2,
            set_current_a=10,
            output_current_a=9.98,
            output_voltage_v=24.56,
            power_w=12.345,
            peak_wavelength_nm=976.123,
            centroid_nm=976.456,
            fwhm_nm=1.23,
            stable_span_w=0.02,
            stable_window_s=3.0,
            spectrum_csv_path="records_spectra/stable_20260708_120000.csv",
        )

        row = record_to_row("2026-07-08 12:00:00", measurement)

        self.assertEqual(
            row,
            [
                "2026-07-08 12:00:00",
                "4.200",
                "10",
                "9.980",
                "24.560",
                "12.345",
                "976.123",
                "976.456",
                "1.230",
                "0.020",
                "3.000",
                "records_spectra/stable_20260708_120000.csv",
            ],
        )

    def test_record_to_row_keeps_nan_blank(self) -> None:
        measurement = CombinedMeasurement(
            elapsed_s=1.0,
            set_current_a=2,
            output_current_a=math.nan,
            output_voltage_v=math.nan,
            power_w=3.0,
            peak_wavelength_nm=math.nan,
            centroid_nm=math.nan,
            fwhm_nm=math.nan,
            stable_span_w=0.0,
            stable_window_s=2.0,
            spectrum_csv_path="",
        )

        row = record_to_row("t", measurement)

        self.assertEqual(row[3], "")
        self.assertEqual(row[4], "")
        self.assertEqual(row[6], "")
        self.assertEqual(row[7], "")
        self.assertEqual(row[8], "")

    def test_record_to_row_keeps_decimal_set_current(self) -> None:
        measurement = CombinedMeasurement(
            elapsed_s=1.0,
            set_current_a=3.5,
            output_current_a=3.5,
            output_voltage_v=10.0,
            power_w=20.0,
            peak_wavelength_nm=976.0,
            centroid_nm=976.0,
            fwhm_nm=1.0,
            stable_span_w=0.01,
            stable_window_s=3.0,
        )

        self.assertEqual(record_to_row("t", measurement)[2], "3.5")

    def test_spectrum_curve_to_rows_exports_all_points(self) -> None:
        rows = spectrum_curve_to_rows([975.1, 975.2, 975.3], [100, 250.5, 120])

        self.assertEqual(
            rows,
            [
                ["wavelength_nm", "intensity"],
                ["975.100000", "100.000000"],
                ["975.200000", "250.500000"],
                ["975.300000", "120.000000"],
            ],
        )

    def test_spectrum_curve_to_rows_rejects_mismatched_lengths(self) -> None:
        with self.assertRaises(ValueError):
            spectrum_curve_to_rows([975.1, 975.2], [100])


if __name__ == "__main__":
    unittest.main()
