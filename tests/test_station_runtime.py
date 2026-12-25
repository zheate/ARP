from __future__ import annotations

import math
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from combined_test.automation import AutomaticTestSettings, AutomaticTestState
from combined_test.concurrency import Signal
from combined_test.core import PowerStabilityDetector, WavelengthStabilityDetector
from combined_test.excel_export import ExcelTestRecord
from combined_test.ch341_ports import Ch341DeviceDescriptor
from combined_test.models import PowerMeterOption, PowerMeterReading, SpectrometerReading
from combined_test.record_store import AttemptValidity
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.export_queue import ExportQueueWorker, ExportTask
from tauri_bridge.station_automatic import (
    automatic_power_stability_span_limit_w,
    automatic_stability_window_s,
    automatic_wavelength_stability_tolerance_nm,
)
from tauri_bridge.station_support import AutomaticPointRetry
from tauri_bridge.settings import JsonSettings


class _FakeController:
    def __init__(self) -> None:
        self.is_connected = True
        self.output_enabled = True
        self.current_a = 0.0
        self.voltage_v = 12.0
        self.writes: list[float] = []

    def set_current(self, value: float) -> None:
        self.current_a = float(value)
        self.writes.append(self.current_a)

    def set_output_current(self, value: float) -> None:
        self.set_current(value)

    def set_output_voltage(self, value: float) -> None:
        self.voltage_v = float(value)

    def set_output_enabled(self, enabled: bool) -> None:
        self.output_enabled = bool(enabled)

    def read_output_current(self) -> float:
        return self.current_a

    def read_output_voltage(self) -> float:
        return self.voltage_v

    def disconnect_device(self) -> bool:
        self.is_connected = False
        return True


class StationRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        settings_path = Path(self.temp_dir.name) / "settings.json"
        self.backend = HeadlessBackend(JsonSettings(settings_path))

    def tearDown(self) -> None:
        self.backend.export_worker.graceful_stop(timeout_s=5.0)
        self.temp_dir.cleanup()

    def test_timed_aging_rejects_invalid_deadlines_without_mutating_settings(self):
        station = self.backend.runtime
        previous = dict(station.configuration)
        for value in ("", "0", "-1,5", "2,2", "2,1", "5,,10", "NaN", "inf", True, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "老化记录点"):
                station.configure({"selectedScriptId": "timed-aging", "agingRecordMinutes": value})
            self.assertEqual(station.configuration, previous)

    def test_timed_aging_all_supplies_keep_ramp_and_interlocks(self):
        station = self.backend.runtime
        for kind in ("ch341", "tdk", "ru", "xfr", "cotek"):
            with self.subTest(kind=kind):
                station.configure({
                    "powerSupplyKind": kind, "selectedScriptId": "timed-aging",
                    "agingRecordMinutes": "0，0.5  3; 180", "initialCurrentA": 2,
                    "targetCurrentA": 7, "currentStepA": 2, "currentPlanMode": "custom",
                    "customCurrentPoints": [{"currentA": 8, "dwellS": 1}],
                })
                settings = station._automatic_settings()
                self.assertEqual(settings.aging_record_times_s, (30, 180, 10800))
                self.assertFalse(settings.use_spectrometer)
                self.assertEqual(settings.current_plan_mode, "range")
                station.power_supply_controller = _FakeController()
                station.power_supply_controller.output_enabled = False
                if kind != "ch341":
                    with (patch.object(station.power_supply_controller, "require_voltage", create=True),
                          patch.object(station.power_supply_controller, "validate_current", create=True)):
                        codes = [b["code"] for b in station.automatic_readiness()["blockers"]]
                        self.assertIn(f"{kind}_output_disabled", codes)
                station.power_supply_controller = None
        with self.assertRaises(ValueError):
            station.configure({"targetCurrentA": 16})
            station._automatic_settings()

    def test_timed_aging_serial_ramps_use_uniform_steps_and_waits(self):
        station = self.backend.runtime
        for kind in ("tdk", "ru", "xfr", "cotek", "az", "ch341"):
            with self.subTest(kind=kind):
                station.configure({
                    "powerSupplyKind": kind, "selectedScriptId": "timed-aging",
                    "initialCurrentA": 1, "targetCurrentA": 6, "currentStepA": 3,
                })
                station.automatic.start(station._automatic_settings(), power_meter_ready=True,
                                        spectrum_meter_ready=False)
                events = []
                with (patch.object(station, "_wait_for_aging_power_meter"),
                      patch.object(station, "_set_automatic_current", side_effect=events.append),
                      patch.object(station, "_wait_automatic_duration",
                                   side_effect=lambda seconds: events.append(("wait", seconds)) or True),
                      patch.object(station, "_run_timed_aging_hold", side_effect=lambda _: events.append("hold"))):
                    station._run_aging_cycle()
                expected = []
                for current in ([1, 4, 6] if kind == "ch341" else [i / 2 for i in range(1, 13)]):
                    expected.append(current)
                    if current < 6:
                        expected.append(("wait", 1.0 if kind == "ch341" else 0.2))
                self.assertEqual(events, [*expected, "hold"])
                station.automatic.set_state(AutomaticTestState.IDLE)

    def test_timed_aging_serial_plan_ignores_old_current_points_and_clamps_last_step(self):
        station = self.backend.runtime
        for target, expected in ((0.23, (0.23,)), (1.23, (0.5, 1.0, 1.23))):
            with self.subTest(target=target):
                station.configure({
                    "powerSupplyKind": "tdk", "selectedScriptId": "timed-aging",
                    "initialCurrentA": 0.11, "currentStepA": 0.17, "targetCurrentA": target,
                })
                station.automatic.start(station._automatic_settings(), power_meter_ready=True,
                                        spectrum_meter_ready=False)
                self.assertEqual(station.automatic.currents, expected)
                station.automatic.set_state(AutomaticTestState.IDLE)

    def _run_timed_aging(self, *, kind="tdk", fault="", schedule="0, 0.01, 0.025", target=5,
                         in_flight_reading=None):
        station = self.backend.runtime
        station.configure({
            "powerSupplyKind": kind, "selectedScriptId": "timed-aging",
            ("agingSchedule" if isinstance(schedule, dict) else "agingRecordMinutes"): schedule,
            "sn": "AGING-1", "outputDir": self.temp_dir.name, "powerMeterResource": "ASRL3::INSTR",
            "initialCurrentA": 2, "targetCurrentA": target, "currentStepA": 2, "rampDownStepA": 3,
        })
        controller = _FakeController()
        controller.output_enabled = kind != "ch341"
        controller.validate_current = MagicMock()
        controller.require_voltage = MagicMock()
        station.power_supply_controller = controller
        station.spectrometer_reader = MagicMock(is_ready=False)
        station.power_meter_reader = MagicMock(is_ready=True)
        clock = SimpleNamespace(now=100.0)
        clock.monotonic = lambda: clock.now
        clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
        station.latest_power = PowerMeterReading(0, 99, False, 0, 3, 99, transaction_started_monotonic_s=clock.now)
        station.latest_power_received_monotonic_s = clock.now
        if fault == "off":
            controller.set_output_enabled = MagicMock(side_effect=OSError("OFF failed"))
        if fault == "ramp_write":
            def write(value):
                if value == 1.0:
                    raise OSError("ramp write failed")
                _FakeController.set_current(controller, value)
            controller.set_current = MagicMock(side_effect=write)

        if fault in {"slow_current", "over_current", "invalid_current", "low_current"}:
            pending = [target - .2, target - .1]
            def read_current():
                if station.automatic.state != AutomaticTestState.WAITING_VOLTAGE:
                    return controller.current_a
                if fault == "over_current":
                    return target + .11
                if fault == "invalid_current":
                    return math.nan
                if fault == "low_current":
                    return 0.
                return pending.pop(0) if pending else target
            controller.read_output_current = read_current

        controller.hold_queries = []
        def trace_read(name, read):
            def tracked():
                if (station.automatic.state == AutomaticTestState.WAITING_VOLTAGE
                        and station.automatic_hold_started_at is not None):
                    controller.hold_queries.append((name, round(clock.now - station.automatic_hold_started_at, 3)))
                    if fault == "voltage_error" and name == "voltage":
                        raise OSError("voltage timeout")
                    if fault == "stop_after_current" and name == "current":
                        station._automatic_stop.set()
                return read()
            return tracked
        controller.read_output_current = trace_read("current", controller.read_output_current)
        controller.read_output_voltage = trace_read("voltage", controller.read_output_voltage)

        # A virtual clock must drive both the recorder and its independent I/O worker.
        def virtual_monitor(end):
            clock.end = end
            controller.target_confirmed_at = clock.now
            controller.monitor_end = end
            clock.next_read = clock.now + 5
            def poll():
                if not station.aging_monitor_stop.is_set():
                    station._read_aging_supply(end, end)
                    clock.next_read = clock.now + 5
            clock.poll = poll
            return SimpleNamespace(set=poll)

        def advance(seconds):
            if station.automatic.state == AutomaticTestState.WAITING_VOLTAGE and station.automatic_hold_started_at is None:
                self.assertFalse(station.aging_power_points)
                if hasattr(clock, "poll"):
                    self.assertIn("首点稳定中", station.automatic_detail)
                    if fault == "settle_stop":
                        station._automatic_stop.set()
                    if clock.now >= clock.next_read and fault != "settle_supply_timeout":
                        clock.poll()
                if fault != "settle_stale":
                    station._on_power_reading(PowerMeterReading(0, 3.27, True, 0, 3, 3.27))
                clock.now += seconds
                return station._automatic_stop.is_set()
            if (in_flight_reading is not None and station.automatic.state == AutomaticTestState.WAITING_VOLTAGE
                    and clock.now == station.automatic_hold_started_at):
                station._on_power_reading(replace(in_flight_reading, transaction_started_monotonic_s=clock.now))
            clock.now += max(seconds, 0.000001)
            if hasattr(clock, "poll") and clock.now >= clock.next_read and clock.now < clock.end:
                clock.poll()
            if fault == "ramp_stop" and station.automatic.state == AutomaticTestState.SETTING_CURRENT:
                station._automatic_stop.set()
            if station.automatic.state == AutomaticTestState.WAITING_VOLTAGE:
                if fault == "meter" and station.aging_power_points:
                    station._on_power_failed("断开")
                if fault == "stop" and station.aging_power_points:
                    station.automatic_terminal_reason = "操作者提前结束测试"
                    station._automatic_stop.set()
                if fault != "stale" and not (fault == "stale_after_first" and station.aging_power_points):
                    elapsed = clock.now - station.automatic_hold_started_at
                    previous = fault == "in_flight" and elapsed < .75
                    watts = 3.27 if previous else 1.23456789 + len(station.aging_power_points)
                    station._on_power_reading(PowerMeterReading(
                        elapsed, watts, False, 0, 3, 111,
                        transaction_started_monotonic_s=station.automatic_hold_started_at - .01 if previous else clock.now - .001,
                    ))
            return station._automatic_stop.is_set()

        with (patch("tauri_bridge.station_automatic.threading.Thread"),
              patch.object(station, "start_spectrometer", side_effect=AssertionError("不使用光谱仪"))):
            station.start_automatic({})
        with (patch("tauri_bridge.station_automatic.time", clock),
              patch("tauri_bridge.station_runtime.time", clock),
              patch.object(station, "_start_aging_monitor", side_effect=virtual_monitor),
              patch.object(station._automatic_stop, "wait", side_effect=advance),
              patch.object(station, "_power_supply_command_delay", return_value=0)):
            station._run_automatic()
        return controller

    def test_timed_aging_interval_plan_includes_exact_endpoint_and_scales_to_5000_hours(self):
        station = self.backend.runtime
        plan = dict(station.configuration["agingSchedule"])
        self.assertEqual(plan, {"durationUnit": "h", "intervalUnit": "min",
                                "durationMs": 7200000, "intervalMs": 300000})
        station.configure({"selectedScriptId": "timed-aging", "agingSchedule": {**plan, "durationMs": 18_000_000_000}})
        times = station._automatic_settings().aging_record_times_s
        self.assertEqual((len(times), times[0], times[1], times[-1]), (60000, 300, 600, 18000000))
        self.assertEqual(sum(1 for _ in times), 60000)
        for value in (0, -1, None, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                station.configure({"agingSchedule": {**plan, "intervalMs": value}})
        with self.assertRaisesRegex(ValueError, "时间单位"):
            station.configure({"agingSchedule": {**plan, "durationUnit": "weeks"}})
        with self.assertRaisesRegex(ValueError, "Excel"):
            station.configure({"agingSchedule": {**plan, "intervalMs": 1}})
        station.configure({"agingSchedule": {**plan, "durationMs": 1000}})
        self.assertEqual(list(station._automatic_settings().aging_record_times_s), [1.0])

    def test_timed_aging_first_sample_excludes_inflight_ramp_read_and_keeps_first_fresh_value(self):
        self._run_timed_aging(fault="in_flight", schedule="0.01, 0.025")
        station = self.backend.runtime
        self.assertEqual(station.automatic_terminal_outcome, "succeeded", station.automatic_terminal_reason)
        points = station.build_aging_power_snapshot()
        self.assertEqual([p["elapsedMinutes"] for p in points], [0.01, 0.025])
        self.assertEqual(points[0]["powerW"], 1.23456789)
        self.assertGreaterEqual(points[0]["receivedS"], .75)
        self.assertAlmostEqual(points[1]["receivedS"], 1.5, delta=0.000002)

    def test_timed_aging_starts_after_current_and_samples_without_stability(self):
        self._run_timed_aging(fault="slow_current")
        station = self.backend.runtime
        self.assertAlmostEqual(station.aging_power_points[0]["receivedS"], .6, delta=.000002)
        self.assertEqual(station.aging_power_points[0]["powerW"], 1.23456789)
        station.power_meter_reader.reset_stability_window.assert_not_called()

    def test_timed_aging_settles_after_confirmed_current_before_the_full_schedule(self):
        plan = dict(durationMs=180000, intervalMs=60000, durationUnit="min", intervalUnit="min", settleMs=12500)
        controller = self._run_timed_aging(kind="az", target=2, fault="slow_current", schedule=plan)
        station = self.backend.runtime
        self.assertEqual(station.automatic_terminal_outcome, "succeeded", station.automatic_terminal_reason)
        self.assertAlmostEqual(station.automatic_hold_started_at - controller.target_confirmed_at, 12.5)
        self.assertAlmostEqual(controller.monitor_end - controller.target_confirmed_at, 192.5)
        self.assertEqual([p["elapsedMinutes"] for p in station.aging_power_points], [1, 2, 3])
        self.assertEqual(station.aging_power_points[0]["powerW"], 1.23456789)
        self.assertAlmostEqual(station.aging_power_points[0]["receivedS"], 60, delta=.000002)
        self.assertAlmostEqual(station.automatic_finished_at - controller.target_confirmed_at, 192.5, delta=1)
        self.assertTrue(station.shutdown_confirmed)

    def test_timed_aging_stop_during_settling(self):
        self._check_settle_interruption("settle_stop")

    def test_timed_aging_meter_timeout_during_settling(self):
        self._check_settle_interruption("settle_stale", "读数超时")

    def test_timed_aging_supply_timeout_during_settling(self):
        self._check_settle_interruption("settle_supply_timeout", "超过 10 秒")

    def _check_settle_interruption(self, fault, reason=""):
        plan = dict(durationMs=3000, intervalMs=1000, durationUnit="min", intervalUnit="min", settleMs=30000)
        controller = self._run_timed_aging(fault=fault, schedule=plan)
        station = self.backend.runtime
        self.assertIn(reason, station.automatic_terminal_reason)
        self.assertIsNone(station.automatic_hold_started_at)
        self.assertFalse(station.aging_power_points)
        self.assertFalse(controller.output_enabled)
        self.assertTrue(station.shutdown_confirmed)
        self.assertTrue(station.aging_monitor_stop.is_set())

    def test_timed_aging_settle_config_validation(self):
        s = self.backend.runtime
        plan = dict(s.configuration["agingSchedule"])
        s.configure({"selectedScriptId": "timed-aging", "agingSchedule": plan})
        self.assertEqual(s._automatic_settings().aging_record_times_s.settle_ms, 0)
        with self.assertRaisesRegex(ValueError, "首点稳定时长单位"):
            s.configure({"agingSchedule": {**plan, "settleUnit": "weeks"}})
        self.assertEqual(s.configuration["agingSchedule"], plan)
        for invalid in (-1, None, 1.2, True, "100", 2**53):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "首点稳定时长"):
                s.configure({"agingSchedule": {**plan, "settleMs": invalid}})
            self.assertEqual(s.configuration["agingSchedule"], plan)

    def test_timed_aging_current_timeout_shuts_down_before_timing(self):
        controller = self._run_timed_aging(fault="low_current")
        self.assertFalse(controller.output_enabled)
        self.assertIn("电流未达到", self.backend.runtime.automatic_terminal_reason)
        self.assertFalse(self.backend.runtime.aging_power_points)

    def test_timed_aging_current_above_tolerance_shuts_down(self):
        controller = self._run_timed_aging(fault="over_current")
        self.assertFalse(controller.output_enabled)
        self.assertIn("电流超过", self.backend.runtime.automatic_terminal_reason)
        self.assertFalse(self.backend.runtime.aging_power_points)

    def test_timed_aging_invalid_current_shuts_down(self):
        controller = self._run_timed_aging(fault="invalid_current")
        self.assertFalse(controller.output_enabled)
        self.assertIn("回读无效", self.backend.runtime.automatic_terminal_reason)
        self.assertFalse(self.backend.runtime.aging_power_points)

    def test_timed_aging_one_interval_records_unstable_reading_at_shutdown(self):
        controller = self._run_timed_aging(schedule="0.01")
        self.assertFalse(controller.output_enabled)
        self.assertEqual(self.backend.runtime.automatic_terminal_outcome, "succeeded")
        self.assertEqual([(p["elapsedMinutes"], p["powerW"]) for p in self.backend.runtime.aging_power_points],
                         [(.01, 1.23456789)])

    def test_timed_aging_supply_health_checks_between_records(self):
        station = self.backend.runtime
        with patch.object(station, "_start_tdk_voltage_read_burst") as burst:
            controller = self._run_timed_aging(kind="az", target=2, schedule={
                "durationUnit": "min", "intervalUnit": "min", "durationMs": 210000, "intervalMs": 60000,
            })
        burst.assert_not_called()
        checks = controller.hold_queries
        self.assertEqual([name for name, _ in checks], ["current", "voltage"] * (len(checks) // 2))
        times = [0] + [t for name, t in checks if name == "current"] + [210]
        self.assertTrue(all(0 <= b - a <= 5.051 for a, b in zip(times, times[1:])))
        self.assertEqual([p["elapsedMinutes"] for p in station.aging_power_points], [1, 2, 3, 3.5])
        self.assertTrue(station.shutdown_confirmed)

    def test_timed_aging_ch341_spacing_reserves_shutdown_and_publishes_pair(self):
        station = self.backend.runtime
        station.power_supply_kind = "ch341"
        controller = _FakeController()
        controller.current_a = 1.99
        station.power_supply_controller = controller
        clock = SimpleNamespace(now=10.)
        clock.monotonic = lambda: clock.now
        clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
        reads = []
        with (patch("tauri_bridge.station_runtime.time", clock),
              patch("tauri_bridge.station_automatic.time", clock),
              patch.object(station, "_wait_power_supply_command_interval", side_effect=clock.sleep),
              patch.object(controller, "read_output_current", side_effect=lambda: reads.append(clock.now) or 1.99),
              patch.object(controller, "read_output_voltage", side_effect=lambda: reads.append(clock.now) or 12.1)):
            station._read_aging_supply(11., 11.)
            self.assertFalse(reads)
            station._read_aging_supply(15., 20.)
            self.assertEqual(reads, [10., 11.1])
            self.assertEqual(station.latest_power_supply_output_current_a, 1.99)
            self.assertEqual(station.latest_power_supply_output_voltage_v, 12.1)

    def test_timed_aging_only_final_record_has_no_extra_queries(self):
        controller = self._run_timed_aging(schedule="0.05")
        self.assertEqual(controller.hold_queries, [])
        self.assertTrue(self.backend.runtime.shutdown_confirmed)

    def test_timed_aging_failed_read_preserves_record_and_shuts_down(self):
        controller = self._run_timed_aging(fault="voltage_error")
        self.assertEqual(controller.hold_queries, [("current", .6), ("voltage", .6)])
        self.assertIn("voltage timeout", self.backend.runtime.automatic_terminal_reason)
        self.assertEqual(len(self.backend.runtime.aging_power_points), 1)
        self.assertTrue(self.backend.runtime.shutdown_confirmed)

    def test_timed_aging_stop_between_queries_skips_voltage(self):
        controller = self._run_timed_aging(fault="stop_after_current")
        self.assertEqual(controller.hold_queries, [("current", .6)])
        self.assertTrue(self.backend.runtime.shutdown_confirmed)

    def test_timed_aging_first_interval_is_recorded_once(self):
        from openpyxl import load_workbook
        controller = self._run_timed_aging(kind="az", target=2, schedule={
            "durationUnit": "min", "intervalUnit": "min", "durationMs": 180000, "intervalMs": 60000,
        })
        station = self.backend.runtime
        self.assertEqual(station.automatic_terminal_outcome, "succeeded", station.automatic_terminal_reason)
        self.assertFalse(controller.output_enabled)
        self.assertTrue(station.shutdown_confirmed)
        points = station.build_aging_power_snapshot()
        self.assertEqual([p["elapsedMinutes"] for p in points], [1, 2, 3])
        self.assertEqual(points[0]["receivedS"], 60)
        self.assertEqual(points[0]["powerW"], 1.23456789)
        self.assertEqual(station.export_status, "completed", station.export_error)
        rows = Path(station.automatic_sample_path).read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[1], "1,1.23456789")
        workbook = load_workbook(station.export_path, read_only=True)
        try:
            self.assertEqual(list(workbook["老化记录"].values)[1:],
                             [(p["elapsedMinutes"], p["powerW"]) for p in points])
        finally:
            workbook.close()

    def test_timed_aging_excludes_read_started_during_ramp_on_same_tick(self):
        from combined_test.devices import PowerMeterReaderThread
        from combined_test.models import PowerMeterSettings

        # A transaction started before the final write can reach the station
        # after it, even with an identical coarse clock stamp. Delay delivery.
        reader = PowerMeterReaderThread(PowerMeterSettings(
            "OPHIR::USB::TEST", 976, 1, 50, 3, .2, "ophir",
        ))
        meter = MagicMock()
        meter.test.return_value = "OK"
        meter.read_power_w.return_value = 0.125
        readings = []
        reader.reading.connect(readings.append)
        reader.reading.connect(lambda _: reader.stop())
        with patch("tools.power_meter_mvp.OphirPowerMeter", return_value=meter):
            reader.run()
        self.assertEqual(len(readings), 1)
        self._run_timed_aging(kind="az", target=2, in_flight_reading=readings[0])
        station = self.backend.runtime
        self.assertEqual(station.automatic_terminal_outcome, "succeeded", station.automatic_terminal_reason)
        self.assertEqual(station.aging_power_points[0]["powerW"], 1.23456789)

    def test_timed_aging_stale_after_first_interval_shuts_down_and_keeps_only_first(self):
        controller = self._run_timed_aging(fault="stale_after_first", schedule="1,3")
        station = self.backend.runtime
        self.assertEqual(station.automatic_terminal_outcome, "aborted_shutdown_confirmed")
        self.assertIn("读数超时", station.automatic_terminal_reason)
        self.assertFalse(controller.output_enabled)
        self.assertEqual([p["powerW"] for p in station.aging_power_points], [1.23456789])

    def test_timed_aging_partial_interval_reaches_csv_and_excel_in_interval_units(self):
        import csv
        from openpyxl import load_workbook
        controller = self._run_timed_aging(schedule={
            "durationUnit": "h", "intervalUnit": "min", "durationMs": 1500, "intervalMs": 600,
        })
        station = self.backend.runtime
        self.assertFalse(controller.output_enabled)
        self.assertTrue(station.shutdown_confirmed)
        self.assertEqual(station.export_status, "completed", station.export_error)
        with Path(station.automatic_sample_path).open(encoding="utf-8-sig", newline="") as stream:
            backup = list(csv.reader(stream))
        self.assertEqual(backup[0], ["时间 (min)", "功率 (W)"])
        self.assertEqual(len(backup), 4)
        self.assertEqual(backup[1], ["0.01", "1.23456789"])
        wb = load_workbook(station.export_path, read_only=True)
        try:
            rows = list(wb["老化记录"].values)
            self.assertEqual(rows[0], tuple(backup[0]))
            self.assertEqual(len(rows), 4)
            self.assertEqual(rows[1], (0.01, 1.23456789))
            for i, due in enumerate((0.6, 1.2, 1.5), 1):
                self.assertEqual(len(backup[i]), 2)
                self.assertAlmostEqual(rows[i][0] * 60, due)
                self.assertAlmostEqual(float(backup[i][0]) * 60, due)
                self.assertAlmostEqual(float(backup[i][1]), rows[i][1])
            conditions = dict(wb["测试条件"].values)
            self.assertAlmostEqual(conditions["记录间隔 (min)"], 0.01)
            self.assertAlmostEqual(conditions["老化总时长 (h)"], 1.5 / 3600)
            self.assertEqual(conditions["目标电流 (A)"], 5)
        finally:
            wb.close()

    def test_timed_aging_meter_fault_keeps_csv_even_if_excel_fails(self):
        with patch("tauri_bridge.station_automatic.save_aging_records", side_effect=PermissionError("locked")):
            self._run_timed_aging(fault="meter", schedule={
                "durationUnit": "d", "intervalUnit": "h", "durationMs": 1500, "intervalMs": 600,
            })
        station = self.backend.runtime
        self.assertTrue(station.shutdown_confirmed)
        self.assertEqual(station.export_status, "failed")
        lines = Path(station.automatic_sample_path).read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "时间 (h),功率 (W)")
        self.assertAlmostEqual(float(lines[1].split(",")[0]), .6 / 3600)
        self.assertEqual(float(lines[1].split(",")[-1]), 1.23456789)

    def test_timed_aging_preserves_all_times_and_exports_after_shutdown(self):
        from openpyxl import load_workbook
        station = self.backend.runtime
        controller = self._run_timed_aging()
        self.assertEqual(station.automatic_terminal_outcome, "succeeded", station.automatic_terminal_reason)
        self.assertEqual(controller.writes, [i / 2 for i in range(1, 11)] + [i / 2 for i in range(9, -1, -1)])
        self.assertEqual(station.record_store.current_session.settings["rampDownStepA"], 0.5)
        self.assertEqual(station.record_store.current_session.settings["rampDownIntervalS"], 0.2)
        self.assertEqual(station.record_store.current_session.settings["initialCurrentA"], 0.5)
        self.assertEqual(station.record_store.current_session.settings["currentStepA"], 0.5)
        self.assertFalse(controller.output_enabled)
        self.assertTrue(station.shutdown_confirmed)
        self.assertEqual(station.export_status, "completed", station.export_error)
        workbook = load_workbook(station.export_path, read_only=True)
        try:
            rows = list(workbook["老化记录"].values)[1:]
            self.assertEqual([r[0] for r in rows], [0.01, 0.025])
            self.assertEqual(dict(workbook["测试条件"].values)["目标电流 (A)"], 5)
            for index, row in enumerate(rows):
                self.assertEqual(len(row), 2)
                self.assertAlmostEqual(row[1], 1.23456789 + index)
                received_s = station.aging_power_points[index]["receivedS"]
                self.assertLessEqual(abs(received_s - row[0] * 60), 0.051)
        finally:
            workbook.close()

    def test_timed_aging_report_matches_csv_for_minutes_hours_and_days(self):
        import csv
        from openpyxl import load_workbook
        from combined_test.automatic_samples import AutomaticSampleRecorder
        from combined_test.excel_export import save_aging_records

        for unit, minutes, expected in (("min", 5, 5), ("h", 30, 0.5), ("d", 1440, 1)):
            with self.subTest(unit=unit):
                path = Path(self.temp_dir.name) / f"{unit}.xlsx"
                schedule = {"durationUnit": "d" if unit != "d" else "h", "intervalUnit": unit,
                            "durationMs": 3 * minutes * 60000, "intervalMs": minutes * 60000}
                session = SimpleNamespace(workbook_path=path, sn="SIM", station="test", started_at_utc="",
                                          settings={**self.backend.runtime.configuration, "agingSchedule": schedule},
                                          termination_reason="完成", shutdown_confirmed=True)
                points = [{"elapsedMinutes": i * minutes, "powerW": 300.123456789 - i} for i in range(1, 4)]
                recorder = AutomaticSampleRecorder(path.with_suffix(".aging.csv"), aging_unit=unit)
                try:
                    for point in points:
                        recorder.write_aging(point["elapsedMinutes"], point["powerW"])
                finally:
                    recorder.close()
                save_aging_records(session, points)
                with recorder.path.open(encoding="utf-8-sig", newline="") as stream:
                    backup = list(csv.reader(stream))
                workbook = load_workbook(path, read_only=True)
                try:
                    rows = list(workbook["老化记录"].values)
                    self.assertEqual(rows[0], (f"时间 ({unit})", "功率 (W)"))
                    self.assertEqual(backup[0], list(rows[0]))
                    self.assertEqual([row[0] for row in rows[1:]], [expected, expected * 2, expected * 3])
                    self.assertEqual([row[0] for row in backup[1:]], [f"{i * expected:g}" for i in range(1, 4)])
                    for i, point in enumerate(points, 1):
                        self.assertAlmostEqual(rows[i][1], point["powerW"], places=9)
                        self.assertEqual(float(backup[i][1]), point["powerW"])
                finally:
                    workbook.close()

    def test_timed_aging_export_failure_can_retry_after_shutdown(self):
        station = self.backend.runtime

        def fail_export(*args):
            self.assertTrue(station.shutdown_confirmed)
            raise PermissionError("busy")

        with patch("tauri_bridge.station_automatic.save_aging_records", side_effect=fail_export):
            self._run_timed_aging()
        self.assertEqual(station.export_status, "failed")
        self.assertEqual(station.export_error, "busy")
        with self.assertRaises(ValueError):
            station.reset_charts()
        station.retry_automatic_export({"outputDir": str(Path(self.temp_dir.name) / "retry")})
        self.assertEqual(station.export_status, "completed", station.export_error)
        self.assertTrue(Path(station.export_path).is_file())
        self.assertEqual(len(station.aging_power_points), 2)

    def test_timed_aging_start_failure_shuts_down_enabled_serial_output(self):
        station = self.backend.runtime
        station.configure({"powerSupplyKind": "tdk", "selectedScriptId": "timed-aging",
                           "sn": "AGING-2", "outputDir": self.temp_dir.name, "powerMeterResource": "ASRL3::INSTR"})
        station.power_supply_controller = _FakeController()
        with (patch.object(station, "start_power_meter", side_effect=RuntimeError("no meter")),
              self.assertRaisesRegex(RuntimeError, "no meter")):
            station.start_automatic({})
        self.assertFalse(station.power_supply_controller.output_enabled)
        self.assertTrue(station.shutdown_confirmed)

    def test_timed_aging_fractional_target_is_sent_once_before_shutdown(self):
        controller = self._run_timed_aging(target=2.23)
        self.assertEqual(controller.writes, [0.5, 1, 1.5, 2, 2.23, 1.73, 1.23, 0.73, 0.23, 0])
        self.assertEqual(self.backend.runtime.automatic_terminal_outcome, "succeeded")

    def test_timed_aging_intermediate_write_failure_aborts_ramp_and_shuts_down(self):
        controller = self._run_timed_aging(fault="ramp_write")
        self.assertEqual([c.args[0] for c in controller.set_current.call_args_list], [0.5, 1, 0])
        self.assertFalse(controller.output_enabled)
        self.assertTrue(self.backend.runtime.shutdown_confirmed)
        self.assertFalse(self.backend.runtime.aging_power_points)
        self.assertIn("ramp write failed", self.backend.runtime.automatic_terminal_reason)

    def test_timed_aging_stop_during_first_step_shuts_down_without_starting_hold(self):
        controller = self._run_timed_aging(fault="ramp_stop")
        self.assertEqual(controller.writes, [0.5, 0])
        self.assertFalse(controller.output_enabled)
        self.assertTrue(self.backend.runtime.shutdown_confirmed)
        self.assertFalse(self.backend.runtime.aging_power_points)

    def test_timed_aging_serial_shutdown_overrides_saved_steps_without_changing_other_scripts(self):
        station = self.backend.runtime
        for kind in ("tdk", "ru", "xfr", "cotek", "az"):
            with self.subTest(kind=kind):
                station.configure({
                    "powerSupplyKind": kind, "selectedScriptId": "timed-aging",
                    "initialCurrentA": 1, "targetCurrentA": 6,
                    "rampDownStepA": 5, "rampDownIntervalS": 1.1,
                })
                station.automatic.settings = station._automatic_settings()
                controller = _FakeController()
                station.power_supply_controller = controller
                station.active_current_a = controller.current_a = 6
                with patch("tauri_bridge.station_automatic.time.sleep") as sleep:
                    station.safe_ramp_down()
                self.assertEqual(controller.writes, [i / 2 for i in range(11, -1, -1)])
                self.assertEqual([call.args for call in sleep.call_args_list], [(0.2,)] * 11)
                self.assertFalse(controller.output_enabled)
                self.assertTrue(station.shutdown_confirmed)
                self.assertEqual(station.configuration["rampDownStepA"], 5)
                self.assertEqual(station.configuration["rampDownIntervalS"], 1.1)
                station.power_supply_controller = None
                station.automatic.settings = None

    def test_timed_aging_emergency_shutdown_before_run_uses_half_amp_steps(self):
        station = self.backend.runtime
        station.configure({"powerSupplyKind": "tdk", "selectedScriptId": "timed-aging"})
        station.power_supply_controller = controller = _FakeController()
        station.active_current_a = controller.current_a = 1.2
        with patch("tauri_bridge.station_automatic.time.sleep") as sleep:
            station.request_emergency_stop()
            station._emergency_ramp_thread.join(2)
        self.assertEqual(controller.writes, [0.7, 0.2, 0])
        self.assertEqual([call.args for call in sleep.call_args_list], [(0.2,), (0.2,)])
        self.assertTrue(station.shutdown_confirmed)

    def test_timed_aging_long_shutdown_only_extends_wait_while_current_is_dropping(self):
        station = self.backend.runtime
        station.configure({"powerSupplyKind": "tdk", "selectedScriptId": "timed-aging",
                           "targetCurrentA": 42})
        station.automatic.settings = station._automatic_settings()
        station.automatic.set_state(AutomaticTestState.RAMPING_DOWN)
        station.active_current_a = 42
        worker = MagicMock()
        worker.join.side_effect = lambda _: setattr(station, "active_current_a", 13)
        worker.is_alive.side_effect = [True, False]
        station._wait_for_shutdown_thread(worker, "timeout")
        self.assertEqual([call.args for call in worker.join.call_args_list], [(30.0,), (30.0,)])
        stalled = MagicMock()
        stalled.is_alive.return_value = True
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            station._wait_for_shutdown_thread(stalled, "timeout")
        stalled.join.assert_called_once_with(30.0)

    def test_timed_aging_ch341_powers_on_and_confirms_off(self):
        controller = self._run_timed_aging(kind="ch341")
        self.assertEqual(controller.writes, [2, 4, 5, 2, 0])
        self.assertFalse(controller.output_enabled)
        self.assertTrue(self.backend.runtime.shutdown_confirmed)

    def test_timed_aging_meter_failure_keeps_partial_records(self):
        controller = self._run_timed_aging(fault="meter")
        station = self.backend.runtime
        self.assertEqual(station.automatic_terminal_outcome, "aborted_shutdown_confirmed")
        self.assertIn("断开", station.automatic_terminal_reason)
        self.assertFalse(controller.output_enabled)
        self.assertEqual(len(station.aging_power_points), 1)
        self.assertTrue(Path(station.export_path).is_file())

    def test_timed_aging_stops_before_next_deadline_on_stale_meter(self):
        controller = self._run_timed_aging(fault="stale", schedule="5,120")
        self.assertFalse(controller.output_enabled)
        self.assertIn("读数超时", self.backend.runtime.automatic_terminal_reason)
        self.assertFalse(self.backend.runtime.aging_power_points)

    def test_timed_aging_operator_stop(self):
        controller = self._run_timed_aging(fault="stop")
        self.assertEqual(controller.writes[-10:], [i / 2 for i in range(9, -1, -1)])
        self.assertFalse(controller.output_enabled)
        self.assertEqual(self.backend.runtime.automatic_terminal_outcome, "stopped_shutdown_confirmed")
        self.assertEqual(len(self.backend.runtime.aging_power_points), 1)

    def test_timed_aging_never_reports_failed_shutdown_as_success(self):
        self._run_timed_aging(fault="off")
        station = self.backend.runtime
        self.assertEqual(station.automatic_terminal_outcome, "shutdown_unconfirmed")
        self.assertFalse(station.shutdown_confirmed)
        self.assertIn("OFF failed", station.automatic_terminal_reason)

    def test_invalid_spectrum_limits_leave_configuration_unchanged(self):
        station = self.backend.runtime
        previous = dict(station.configuration)
        for values in ({"pibHalfRangeNm": 21}, {"pibHalfRangeNm": 0},
                       {"pibMinimumPercent": 101}, {"fwhmMaximumNm": 0},
                       {"pibCenterWavelengthNm": 1, "pibHalfRangeNm": 2}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                station.configure(values)
            self.assertEqual(station.configuration, previous)

    def test_pib_guard_uses_active_sensor_and_does_not_block_power_only(self):
        station = self.backend.runtime
        station.configure({"pibCenterWavelengthNm": 455, "pibHalfRangeNm": 3})
        def codes():
            return {b["code"] for b in station.automatic_readiness()["blockers"]}
        self.assertNotIn("invalid_pib_band", codes())
        station.spectrometer_reader = MagicMock(is_ready=True)
        self.assertIn("spectrum_pending", codes())
        station.latest_spectrum = SimpleNamespace(wavelength=[829, 973, 974, 975, 1000])
        self.assertIn("invalid_pib_band", codes())
        with self.assertRaisesRegex(ValueError, "452.*458.*829.*1000"):
            station._require_automatic_ready()
        with self.assertRaisesRegex(ValueError, "停止光谱采集"):
            station.configure({"pibCenterWavelengthNm": 974})
        self.assertEqual(station.configuration["pibCenterWavelengthNm"], 455)
        station.spectrometer_reader = None
        station.configure({"pibCenterWavelengthNm": 974})
        station.spectrometer_reader = MagicMock(is_ready=True)
        self.assertNotIn("invalid_pib_band", codes())

    def test_configuration_updates_the_single_runtime(self) -> None:
        self.backend.dispatch("app.configure", {"sn": "SN-001", "targetCurrentA": 10.0})
        snapshot = self.backend.snapshot()
        self.assertEqual(snapshot["configuration"]["sn"], "SN-001")
        self.assertEqual(self.backend.runtime.configuration["targetCurrentA"], 10.0)
        self.assertFalse(hasattr(self.backend, "stations"))
        for removed in ("activeStation", "stations", "configurations"):
            self.assertNotIn(removed, snapshot)

    def test_stability_snapshot_tracks_current_generation_and_survives_view_changes(self) -> None:
        station = self.backend.runtime
        station.automatic.currents = (0.6, 2.0)
        station.automatic.current_index = 0
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station.power_meter_reader = MagicMock(is_ready=True)
        station.power_meter_reader.reset_stability_window.return_value = 7
        station._begin_automatic_measurement_window(0.6)
        reading = PowerMeterReading(
            elapsed_s=3.3, power_w=1.3, stable=False, stable_span_w=0.05,
            stable_window_s=3.3, stable_median_w=1.3,
            stability_generation=7, stable_duration_s=3.3, transaction_started_monotonic_s=time.monotonic(),
        )
        station._on_power_reading(replace(reading, stability_generation=6))
        self.assertFalse(self.backend.snapshot()["automaticTest"]["stability"]["hasReading"])
        station._on_power_reading(reading)
        for view in ("automatic", "manual", "automatic"):
            progress = self.backend.snapshot({"view": view})["automaticTest"]["stability"]
            self.assertEqual(progress["elapsedS"], 3.3)
            self.assertEqual(progress["requiredS"], 8.0)
            self.assertNotIn("spanLimitW", progress)
            self.assertEqual(progress["quality"], "live")
            self.assertFalse(progress["powerStable"])
        station._on_power_reading(replace(reading, stable_duration_s=4.96, elapsed_s=3.4))
        self.assertEqual(self.backend.snapshot()["automaticTest"]["stability"]["elapsedS"], 4.9)
        station._on_power_reading(replace(reading, stable=True, stable_duration_s=8.0, elapsed_s=3.5))
        self.assertEqual(self.backend.snapshot()["automaticTest"]["stability"]["elapsedS"], 8.0)
        station.automatic.current_index = 1
        station.automatic.state = AutomaticTestState.SETTING_CURRENT
        self.assertFalse(self.backend.snapshot()["automaticTest"]["stability"]["hasReading"])
        station.power_meter_reader.reset_stability_window.return_value = 8
        station._begin_automatic_measurement_window(2.0)
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station._on_power_reading(reading)
        progress = self.backend.snapshot()["automaticTest"]["stability"]
        self.assertEqual(progress["elapsedS"], 0.0)
        self.assertEqual(progress["requiredS"], 8.0)
        self.assertNotIn("spanLimitW", progress)

    def test_stability_snapshot_rejects_stale_data_and_freezes_on_pause_or_completion(self) -> None:
        station = self.backend.runtime
        station.automatic.currents = (0.6,)
        station.automatic.current_index = 0
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station.power_meter_reader = MagicMock(is_ready=True)
        station.power_meter_reader.reset_stability_window.return_value = 7
        station._begin_automatic_measurement_window(0.6)
        reading = PowerMeterReading(
            elapsed_s=3.3, power_w=1.3, stable=False, stable_span_w=0.05,
            stable_window_s=3.3, stable_median_w=1.3,
            stability_generation=7, stable_duration_s=3.3, transaction_started_monotonic_s=time.monotonic(),
        )
        station._on_power_reading(reading)
        station.latest_power_received_monotonic_s -= 60
        self.assertEqual(self.backend.snapshot()["automaticTest"]["stability"]["elapsedS"], 0.0)
        station.automatic.state = AutomaticTestState.PAUSED
        station._on_power_reading(replace(reading, stable_duration_s=0.0, elapsed_s=3.4))
        self.assertEqual(self.backend.snapshot()["automaticTest"]["stability"]["elapsedS"], 3.3)
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station._on_power_reading(replace(reading, stable=True, stable_duration_s=8.0, elapsed_s=3.5))
        station.automatic.state = AutomaticTestState.COMPLETED
        station._on_power_reading(replace(reading, stable_duration_s=0.0, elapsed_s=3.4))
        progress = self.backend.snapshot()["automaticTest"]["stability"]
        self.assertTrue(progress["powerStable"])
        self.assertEqual(progress["elapsedS"], 8.0)

    def _simulate_stable_hold(self, *, stable=lambda _t: True, samples=lambda _t: True, wave=lambda _t: True, power=lambda _t: 1.3, spectral=False, dwell=0.0, pause=False, stop_at=None, full_point=False, point_count=2, index=0, power_supply_kind="ch341", voltage_v=12.0):
        station = self.backend.runtime
        station.power_supply_kind = power_supply_kind
        station.configuration["powerSupplyKind"] = power_supply_kind
        clock = [0.0]
        paused = [False]
        settings = AutomaticTestSettings(use_spectrometer=spectral, point_timeout_s=20.0)
        station.automatic.settings = settings
        station.automatic.currents = (0.6, 2.0)[:point_count]
        station.automatic.current_index = index
        station.automatic.dwell_times_s = (dwell,) * point_count
        current_a = station.automatic.current_a
        # This fixture measures the stable hold after reaching the requested point.
        station.active_current_a = current_a
        station.automatic.state = AutomaticTestState.WAITING_VOLTAGE
        station.automatic_stability_generation = 0
        station.power_meter_reader = MagicMock(is_ready=True)
        if spectral:
            station.spectrometer_reader = MagicMock(is_ready=True)
        voltage_times = []

        def publish():
            now = clock[0]
            if samples(now):
                station._on_power_reading(PowerMeterReading(now, power(now), stable(now), 0.01, 10.0, 1.3))
            if spectral:
                station.latest_spectrum = SimpleNamespace(
                    saturation=SimpleNamespace(saturated=False), stats=None, smsr=None,
                    wavelength=[974, 975, 976, 977, 978], intensity=[10, 20, 30, 20, 10], peak_annotations=(),
                    peak_intensity=60000.0,
                )
                station.latest_spectrum_received_monotonic_s = now
                station.spectrum_revision += 1
                station.latest_wavelength_stable = wave(now)

        def advance(seconds):
            clock[0] = round(clock[0] + seconds, 6)
            publish()
            return stop_at is not None and clock[0] >= stop_at

        def resume():
            if pause and not paused[0] and clock[0] >= 2:
                paused[0] = True
                clock[0] += 3
                return 3.0
            return 0.0

        def read_voltage():
            voltage_times.append(clock[0])
            return voltage_v

        supply = MagicMock()
        supply.read_output_voltage.side_effect = read_voltage
        with (
            patch("tauri_bridge.station_automatic.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(station, "_await_automatic_resume", side_effect=resume),
            patch.object(station._automatic_stop, "wait", side_effect=advance),
            patch.object(station, "_wait_for_automatic_acquisition"),
            patch.object(station, "_set_automatic_current"),
            patch.object(station, "_reserve_power_supply_command"),
            patch.object(station, "_require_power_supply", return_value=supply),
            patch.object(station.record_store, "queue"),
        ):
            publish()
            if full_point:
                with patch.object(station, "_wait_for_automatic_stability", return_value=(station.latest_power, None, 0, 0)):
                    station._run_automatic_point(index, current_a, settings)
            else:
                station._wait_for_automatic_stable_hold(settings, current_a, index, 0, 0)
            progress = self.backend.snapshot()["automaticTest"]["stability"]
        return clock[0], progress, voltage_times

    def test_thermal_snapshot_tracks_selected_commits_in_capture_order(self) -> None:
        station = self.backend.runtime
        store = station.record_store
        store.begin_session(Path(self.temp_dir.name), "THERMAL", datetime.now(),
                            test_station="bench", mode="automatic", settings={"testTemperatureC": "TEC 25"})
        station.stable_power_points.update({1.0: 1.0, 2.0: 2.0, 3.0: 3.0})
        record = ExcelTestRecord(1.0, 4.0, 1.0, 0.25, 451.0, 450.1, 1.0, 0.9, [], [])
        store.queue(record)
        store.queue(replace(record, current_a=2.0, power_w=2.0, centroid_nm=450.5))
        store.queue(replace(record, centroid_nm=450.2))
        snapshot = self.backend.snapshot()
        thermal = snapshot["measurements"]["thermal"]
        self.assertEqual(thermal["temperature"], "TEC 25")
        self.assertEqual([(p["currentA"], p["centroidNm"]) for p in thermal["points"]],
                         [(2.0, 450.5), (1.0, 450.2)])
        delta = self.backend.snapshot({"since": snapshot["seriesRevisions"]})
        self.assertNotIn("thermal", delta.get("measurements", {}))
        station.stable_power_points.clear()
        self.assertNotIn("thermal", self.backend.snapshot()["measurements"])

    def test_zero_voltage_preserves_power_and_omits_invalid_efficiency(self) -> None:
        self._simulate_stable_hold(full_point=True, index=1, voltage_v=0.0)
        point = self.backend.snapshot()["measurements"]["stable"][-1]
        self.assertEqual(point, {"currentA": 2.0, "powerW": 1.3, "efficiencyPercent": None})
        self._simulate_stable_hold(full_point=True, index=1, voltage_v=12.0)
        point = self.backend.snapshot()["measurements"]["stable"][-1]
        self.assertEqual(point["efficiencyPercent"], 1.3 / 2.0 / 12.0 * 100.0)

    def test_voltage_and_record_wait_for_five_continuous_stable_seconds(self) -> None:
        elapsed, progress, voltage_times = self._simulate_stable_hold(full_point=True)
        self.assertEqual(elapsed, 5.0)
        self.assertEqual(voltage_times, [5.0])
        self.assertEqual(progress["holdElapsedS"], 5.0)
        self.assertEqual(progress["holdRequiredS"], 5.0)

    def test_tdk_reads_final_voltage_immediately_after_stability_including_last_point(self) -> None:
        for point_count, index in ((2, 0), (2, 1), (1, 0)):
            with self.subTest(point_count=point_count, index=index):
                elapsed, progress, voltage_times = self._simulate_stable_hold(
                    power_supply_kind="tdk", full_point=True, point_count=point_count, index=index,
                )
                self.assertEqual(elapsed, 0.0)
                self.assertEqual(voltage_times, [0.0])
                self.assertEqual(progress["holdRequiredS"], 0.0)
                self.assertEqual(self.backend.runtime.latest_power_supply_output_voltage_v, 12.0)

    def test_tdk_keeps_explicit_dwell_and_requires_stable_live_power_and_wavelength(self) -> None:
        cases = (
            ({"dwell": 4.0}, 4.0),
            ({"dwell": 4.0, "pause": True}, 7.0),
            ({"dwell": 4.0, "stable": lambda t: not 1.0 <= t < 3.0}, 4.0),
            ({"dwell": 4.0, "stable": lambda t: not 3.0 <= t < 6.0}, 6.0),
            ({"stable": lambda t: t >= 2.0}, 2.0),
            ({"samples": lambda t: t >= 2.0}, 2.0),
            ({"spectral": True, "wave": lambda t: t >= 2.0}, 2.0),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                elapsed, progress, voltage_times = self._simulate_stable_hold(
                    power_supply_kind="tdk", full_point=True, **params,
                )
                self.assertEqual(elapsed, expected)
                self.assertEqual(voltage_times, [expected])
                self.assertEqual(progress["holdRequiredS"], 0.0)

    def test_tdk_direct_voltage_read_still_honors_stop_and_stability_timeout(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "自动测试已停止"):
            self._simulate_stable_hold(power_supply_kind="tdk", dwell=4.0, stop_at=2.0)
        with self.assertRaisesRegex(TimeoutError, "等待稳定超时"):
            self._simulate_stable_hold(power_supply_kind="tdk", stable=lambda _t: False)

    def test_custom_dwell_records_measured_power_each_second_during_excursion(self) -> None:
        recorder = MagicMock()
        self.backend.runtime.automatic_sample_recorder = recorder
        elapsed, _, _ = self._simulate_stable_hold(
            power_supply_kind="tdk", full_point=True, dwell=4.0,
            stable=lambda t: not 1 <= t < 3,
            power=lambda t: 0.8 if 1 <= t < 3 else 1.3,
        )
        self.assertEqual(elapsed, 4.0)
        rows = [call.args[0] for call in recorder.write.call_args_list]
        self.assertEqual([(row.point_elapsed_s, row.optical_power_w) for row in rows],
                         [(1, 0.8), (2, 0.8), (3, 1.3), (4, 1.3)])

    def test_tdk_timeout_validation_no_longer_includes_removed_confirmation(self) -> None:
        station = self.backend.runtime
        station.power_supply_kind = "tdk"
        station.configuration.update({"initialCurrentA": 2.0, "pointTimeoutS": 10.5})
        self.assertEqual(station._automatic_settings().point_timeout_s, 10.5)
        station.power_supply_kind = "ch341"
        with self.assertRaisesRegex(ValueError, "单点超时"):
            station._automatic_settings()

    def test_auto_integration_timeout_requires_two_windows_only_with_active_spectrum(self) -> None:
        station = self.backend.runtime
        station.configuration.update(autoIntegration=True)
        for supply, base, minimum in (("tdk", 10.5, 15.0), ("ch341", 20.5, 25.0)):
            with self.subTest(supply=supply):
                station.power_supply_kind = supply
                station.spectrometer_reader = None
                station.configuration["pointTimeoutS"] = base
                self.assertEqual(station._automatic_settings().point_timeout_s, base)
                station.spectrometer_reader = MagicMock(is_ready=True)
                with self.assertRaisesRegex(ValueError, f"单点超时不能小于 {minimum:.1f} s"):
                    station._automatic_settings()
                station.configuration["pointTimeoutS"] = minimum
                self.assertEqual(station._automatic_settings().point_timeout_s, minimum)
                station.configuration.update(autoIntegration=False, pointTimeoutS=base)
                self.assertEqual(station._automatic_settings().point_timeout_s, base)
                station.configuration["autoIntegration"] = True

    def test_automatic_point_shares_timeout_across_stability_and_hold(self) -> None:
        station = self.backend.runtime
        station.power_supply_kind = "ch341"
        settings = AutomaticTestSettings(use_spectrometer=False, point_timeout_s=6.0)
        station.automatic.settings = settings
        station.automatic.currents = (2.0,)
        station.automatic.current_index = 0
        reading = PowerMeterReading(4.0, 4.0, True, 0.0, 4.0, 4.0)

        for dwell in (0.0, 3.0):
            with self.subTest(dwell=dwell):
                station.automatic.dwell_times_s = (dwell,)
                clock = 0.0
                pauses = iter(((1.0, 3.0), (8.0, 2.0)))
                next_pause = next(pauses)
                first_stable = False

                def advance(seconds):
                    nonlocal clock
                    clock = round(clock + seconds, 6)
                    return False

                def resume():
                    nonlocal clock, next_pause
                    if next_pause is not None and clock >= next_pause[0]:
                        duration = next_pause[1]
                        clock += duration
                        next_pause = next(pauses, None)
                        return duration
                    return 0.0

                def measure(**_kwargs):
                    nonlocal first_stable
                    if clock >= 7.0 and not first_stable:
                        first_stable = True
                        return reading, None
                    return None

                with (
                    patch("tauri_bridge.station_automatic.time.monotonic", side_effect=lambda: clock),
                    patch("tauri_bridge.station_automatic.time.sleep", side_effect=advance),
                    patch.object(station._automatic_stop, "wait", side_effect=advance),
                    patch.object(station, "_await_automatic_resume", side_effect=resume),
                    patch.object(station, "_wait_for_automatic_acquisition"),
                    patch.object(station, "_set_automatic_current"),
                    patch.object(station, "_begin_automatic_measurement_window", return_value=(0, 0)),
                    patch.object(station, "_fresh_automatic_measurement", side_effect=measure),
                    patch.object(station, "_require_power_supply") as supply,
                ):
                    with self.assertRaisesRegex(TimeoutError, "未能连续保持稳定"):
                        station._run_automatic_point(0, 2.0, settings)

                self.assertTrue(first_stable)
                self.assertIsNone(next_pause)
                self.assertEqual(clock, 6.0 + 3.0 + 2.0 + dwell)
                supply.assert_not_called()

    def test_final_point_waits_ten_seconds_and_reports_the_matching_target(self) -> None:
        for point_count, index in ((1, 0), (2, 1)):
            with self.subTest(point_count=point_count):
                elapsed, progress, voltage_times = self._simulate_stable_hold(full_point=True, point_count=point_count, index=index)
                self.assertEqual(elapsed, 10.0)
                self.assertEqual(voltage_times, [10.0])
                self.assertEqual(progress["holdElapsedS"], 10.0)
                self.assertEqual(progress["holdRequiredS"], 10.0)

    def test_final_point_instability_restarts_the_full_ten_seconds(self) -> None:
        elapsed, progress, voltage_times = self._simulate_stable_hold(stable=lambda t: not 2 <= t < 3, full_point=True, index=1)
        self.assertEqual(elapsed, 13.0)
        self.assertEqual(voltage_times, [13.0])
        self.assertEqual(progress["holdRequiredS"], 10.0)

    def test_instability_during_hold_restarts_the_full_five_seconds(self) -> None:
        elapsed, _, voltage_times = self._simulate_stable_hold(stable=lambda t: not 2 <= t < 3, full_point=True)
        self.assertEqual(elapsed, 8.0)
        self.assertEqual(voltage_times, [8.0])

    def test_sampling_gap_during_hold_restarts_confirmation(self) -> None:
        elapsed, _, _ = self._simulate_stable_hold(samples=lambda t: not 2 <= t < 4)
        self.assertEqual(elapsed, 9.0)

    def test_wavelength_instability_also_restarts_confirmation(self) -> None:
        elapsed, _, _ = self._simulate_stable_hold(spectral=True, wave=lambda t: not 2 <= t < 3)
        self.assertEqual(elapsed, 8.0)

    def test_custom_dwell_must_finish_as_well_as_stability_confirmation(self) -> None:
        elapsed, progress, _ = self._simulate_stable_hold(dwell=12.0)
        self.assertEqual(elapsed, 12.0)
        self.assertEqual(progress["holdElapsedS"], 5.0)

    def test_pause_requires_a_new_stable_interval_after_resume(self) -> None:
        elapsed, _, _ = self._simulate_stable_hold(pause=True)
        self.assertGreaterEqual(elapsed, 10.0)

    def test_confirmation_honors_stop_and_times_out_without_new_samples(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "自动测试已停止"):
            self._simulate_stable_hold(stop_at=2.0)
        with self.assertRaisesRegex(TimeoutError, "连续保持稳定 5 秒"):
            self._simulate_stable_hold(samples=lambda t: t == 0)

    def test_run_summary_duration_is_live_then_freezes_and_context_is_copied(self) -> None:
        station = self.backend.runtime
        self.assertIsNone(self.backend.snapshot()["automaticTest"]["elapsedS"])
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station.automatic_started_at = 100.0
        station.automatic_run_context = {"sn": "SN-TEST", "station": "站别 1"}
        station.configuration["sn"] = "SN-EDITED"
        with patch("tauri_bridge.snapshot_builder.time.monotonic", return_value=256.9):
            active = self.backend.snapshot()["automaticTest"]
        self.assertEqual(active["elapsedS"], 156)
        self.assertEqual(active["runContext"]["sn"], "SN-TEST")
        active["runContext"]["sn"] = "MUTATED"
        self.assertEqual(station.automatic_run_context["sn"], "SN-TEST")
        station.automatic.state = AutomaticTestState.COMPLETED
        station.automatic_finished_at = 263.2
        with patch("tauri_bridge.snapshot_builder.time.monotonic", return_value=999.0):
            self.assertEqual(self.backend.snapshot()["automaticTest"]["elapsedS"], 163)

    def test_spectrum_smoothing_is_enabled_by_default_and_persists(self) -> None:
        self.assertTrue(self.backend.runtime.configuration["spectrumSmoothing"])
        self.backend.dispatch("app.configure", {"spectrumSmoothing": False})
        self.assertFalse(self.backend.snapshot()["configuration"]["spectrumSmoothing"])
        restarted = HeadlessBackend(JsonSettings(Path(self.temp_dir.name) / "settings.json"))
        try:
            self.assertFalse(restarted.runtime.configuration["spectrumSmoothing"])
        finally:
            restarted.export_worker.graceful_stop(timeout_s=5.0)

    def test_spectrum_smoothing_rejects_non_boolean_values_without_mutating_configuration(self) -> None:
        original = dict(self.backend.runtime.configuration)
        for value in ("false", 0, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "spectrumSmoothing"):
                self.backend.dispatch("app.configure", {"stationId": "1", "spectrumSmoothing": value})
            self.assertEqual(self.backend.runtime.configuration, original)

    def test_automatic_spectrum_follows_active_acquisition(self) -> None:
        station = self.backend.runtime

        self.assertFalse(station._automatic_settings().use_spectrometer)

        station.configuration.update(
            {
                "spectrometerResource": "Ocean Insight | 设备 ID 7",
                "spectrometerDeviceId": 7,
            }
        )
        self.assertFalse(station._automatic_settings().use_spectrometer)

        station.spectrometer_reader = SimpleNamespace(is_ready=True)
        self.assertTrue(station._automatic_settings().use_spectrometer)

    def test_low_current_automatic_points_use_relaxed_wavelength_stability(self) -> None:
        low_current_detector = WavelengthStabilityDetector(
            3.0,
            automatic_wavelength_stability_tolerance_nm(2.0),
        )
        normal_current_detector = WavelengthStabilityDetector(
            3.0,
            automatic_wavelength_stability_tolerance_nm(2.01),
        )
        samples = (976.0, 976.15, 976.3, 976.45, 976.3, 976.15, 976.0)

        for elapsed_s, wavelength_nm in zip(
            (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0),
            samples,
        ):
            low_result = low_current_detector.add_sample(elapsed_s, wavelength_nm)
            normal_result = normal_current_detector.add_sample(elapsed_s, wavelength_nm)

        self.assertTrue(low_result.stable)
        self.assertFalse(normal_result.stable)
        self.assertEqual(low_current_detector.tolerance, 0.5)
        self.assertEqual(normal_current_detector.tolerance, 0.2)
        for current in (0.1, 1.0, 2.0, 2.0 + 1e-9):
            self.assertEqual(automatic_wavelength_stability_tolerance_nm(current), 0.5)
        for current in (None, -1, 0, 2.0 + 2e-9):
            self.assertEqual(automatic_wavelength_stability_tolerance_nm(current), 0.2)

    def test_automatic_exit_restores_configured_manual_window_and_limit(self) -> None:
        station = self.backend.runtime
        reader = MagicMock()
        station.power_meter_reader = reader
        station.configuration.update(stableWindowS=3.25, stabilityLimitPercent=0.35)
        for failure in (None, RuntimeError("自动测试已停止")):
            with (
                self.subTest(failure=failure),
                patch.object(station, "safe_ramp_down"),
                patch.object(station, "_queue_automatic_export"),
                patch.object(station, "record_store"),
                patch.object(station, "_run_automatic_point", side_effect=failure),
            ):
                station.automatic.settings = AutomaticTestSettings()
                station.automatic.currents = (1.0,)
                station._begin_automatic_measurement_window(1.0)
                self.assertIsNotNone(station._power_point)
                if failure:
                    station._automatic_stop.set()
                station._run_automatic()
                self.assertIsNone(station._power_point)

    def test_automatic_start_and_point_reset_wavelength_under_the_reading_lock(self) -> None:
        station = self.backend.runtime
        station.power_supply_controller = _FakeController()
        station.configuration["powerMeterResource"] = "ASRL3::INSTR"
        station.power_meter_reader = MagicMock(is_ready=True)
        resets = []

        def detector(window_s, tolerance):
            self.assertTrue(station._lock._is_owned())
            resets.append((window_s, tolerance))
            return WavelengthStabilityDetector(window_s, tolerance)

        with (
            patch("tauri_bridge.station_automatic.WavelengthStabilityDetector", side_effect=detector),
            patch("tauri_bridge.station_automatic.threading.Thread"),
            patch.object(station, "_begin_recording_session"),
            patch.object(station, "_fresh_automatic_measurement", return_value=(MagicMock(), None)),
        ):
            station.start_automatic({"sn": "LOCK-TEST"})
            station.latest_wavelength_stable = True
            station.latest_wavelength_span_nm = 0.01
            station._wait_for_automatic_stability(station.automatic.settings, 1.0)
        self.assertEqual(resets, [(5.0, 0.2), (5.0, 0.5)])
        self.assertFalse(station.latest_wavelength_stable)
        self.assertEqual(station.latest_wavelength_span_nm, math.inf)

    def test_standard_test_keeps_five_seconds_of_wavelength_stability(self) -> None:
        window_s = automatic_stability_window_s("standard", 3.0)
        detector = WavelengthStabilityDetector(window_s, 0.2)

        for elapsed_s in range(5):
            result = detector.add_sample(float(elapsed_s), 976.0)

        self.assertEqual(window_s, 5.0)
        self.assertFalse(result.stable)
        self.assertTrue(detector.add_sample(5.0, 976.0).stable)
        self.assertEqual(
            automatic_stability_window_s("hold-points", 3.0),
            3.0,
        )
        self.assertIsNone(automatic_power_stability_span_limit_w(2.0))
        self.assertIsNone(automatic_power_stability_span_limit_w(2.01))

    def test_low_current_uses_two_plus_eight_seconds(self) -> None:
        station = self.backend.runtime
        reader = MagicMock()
        station.power_meter_reader = reader
        station._begin_automatic_measurement_window(0.6)
        detector = PowerStabilityDetector()
        for i in range(51):
            result = detector.add_sample(i / 10, 1.25 + (i % 2) * 0.1)
        self.assertFalse(result.stable)
        self.assertGreater(result.stability_percent, 0.2)
        self.assertEqual(result.window_s, 5)
        for i in range(51, 102):
            result = detector.add_sample(i / 10, 1.25 + (i % 2)*.1)
        self.assertTrue(result.stable)

    def test_point_specific_power_limits_are_reset_when_current_changes(self) -> None:
        station = self.backend.runtime
        reader = MagicMock()
        station.power_meter_reader = reader

        for script_id, normal_window_s in (("standard", 5.0), ("hold-points", 3.0)):
            station.configuration["selectedScriptId"] = script_id
            for current_a, expected_span_w, expected_window_s in (
                (0.1, None, normal_window_s), (0.6, None, normal_window_s), (0.59, None, normal_window_s),
                (0.7, None, normal_window_s), (1.0, None, normal_window_s), (1.99, None, normal_window_s),
                (2.0, None, normal_window_s), (2.01, None, normal_window_s),
                (None, None, normal_window_s), (0.6, None, normal_window_s),
            ):
                with self.subTest(script_id=script_id, current_a=current_a):
                    reader.reset_mock()
                    station._begin_automatic_measurement_window(current_a)
                    self.assertEqual(self.backend.snapshot()["automaticTest"]["stability"]["requiredS"], 8)
                    reader.reset_stability_window.assert_called_once_with()

    def test_all_meter_brands_share_limits_windows_and_snapshot(self) -> None:
        station = self.backend.runtime
        station.power_meter_reader = MagicMock()
        for driver in ("ophir", "laserpoint", "coherent", "caihuang", "gentec", "fieldbest"):
            station.configuration["powerMeterDriverKind"] = driver
            station._begin_automatic_measurement_window(20.)
            self.assertIsNotNone(station._power_point)
            snapshot = self.backend.snapshot()["automaticTest"]["stability"]
            self.assertEqual(snapshot["requiredS"], 8)
            self.assertNotIn("spanLimitW", snapshot)

    def test_low_current_point_timeout_uses_the_same_window_budget(self) -> None:
        station = self.backend.runtime
        station.configuration.update({"initialCurrentA": 0.6, "pointTimeoutS": 19.9})
        with self.assertRaisesRegex(ValueError, "单点超时不能小于 20.0 s"):
            station._automatic_settings()
        station.configuration["pointTimeoutS"] = 20.5
        self.assertEqual(station._automatic_settings().point_timeout_s, 20.5)

        station.configuration.update({"initialCurrentA": 2.0, "pointTimeoutS": 20.5})
        self.assertEqual(station._automatic_settings().point_timeout_s, 20.5)

        # A custom hold at 2 A only passes through low currents while ramping.
        station.power_supply_kind = "tdk"
        station.configuration.update({
            "initialCurrentA": 0.6,
            "currentPlanMode": "custom",
            "customCurrentPoints": [{"currentA": 2.0, "dwellS": 5.0}],
        })
        self.assertEqual(station._automatic_settings().point_timeout_s, 20.5)

    def test_two_amp_monotonic_wavelength_drift_is_not_stable(self) -> None:
        detector = WavelengthStabilityDetector(
            3.0,
            automatic_wavelength_stability_tolerance_nm(2.0),
        )

        for elapsed_s, wavelength_nm in zip(
            (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0),
            (976.0, 976.075, 976.15, 976.225, 976.3, 976.375, 976.45),
        ):
            result = detector.add_sample(elapsed_s, wavelength_nm)

        self.assertFalse(result.stable)
        self.assertLessEqual(result.span_w, 0.5)

    def test_other_currents_also_reject_monotonic_wavelength_drift(self) -> None:
        detector = WavelengthStabilityDetector(
            3.0,
            automatic_wavelength_stability_tolerance_nm(6.0),
        )

        for elapsed_s, wavelength_nm in zip(
            (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0),
            (976.0, 976.03, 976.06, 976.09, 976.12, 976.15, 976.18),
        ):
            result = detector.add_sample(elapsed_s, wavelength_nm)

        self.assertFalse(result.stable)
        self.assertLessEqual(result.span_w, 0.2)
        self.assertEqual(detector.tolerance, 0.2)

    def test_automatic_readiness_matches_start_requirements(self) -> None:
        station = self.backend.runtime
        station.power_supply_controller = _FakeController()

        readiness = station.automatic_readiness()

        self.assertFalse(readiness["ready"])
        blocker_codes = {item["code"] for item in readiness["blockers"]}
        self.assertIn("missing_sn", blocker_codes)
        self.assertIn("power_meter_not_selected", blocker_codes)
        self.assertNotIn("spectrometer_not_selected", blocker_codes)
        with self.assertRaisesRegex(ValueError, "请填写产品 SN"):
            station.start_automatic({})

        station.configuration.update(
            {
                "sn": "SN-READY",
                "powerMeterResource": "ASRL3::INSTR",
            }
        )
        self.assertTrue(station.automatic_readiness()["ready"])

    def test_automatic_readiness_only_requires_ch341_ramp_down_command_interval(self) -> None:
        for kind in ("tdk", "ch341"):
            station = self.backend.runtime
            station.power_supply_controller = _FakeController()
            station.power_supply_kind = kind
            station.configuration.update(
                {
                    "powerSupplyKind": kind,
                    "sn": f"RAMP-INTERVAL-{kind}",
                    "outputDir": self.temp_dir.name,
                    "powerMeterResource": "ASRL3::INSTR",
                    "selectedScriptId": "standard",
                }
            )
            for interval_s in (0.0, 0.1, 1.0, 1.1):
                with self.subTest(kind=kind, interval_s=interval_s):
                    station.configuration["rampDownIntervalS"] = interval_s
                    readiness = station.automatic_readiness()
                    if kind == "tdk" or interval_s >= 1.1:
                        self.assertTrue(readiness["ready"], readiness["blockers"])
                        self.assertEqual(station._require_automatic_ready().ramp_down_interval_s,
                                         0.2 if kind == "tdk" else interval_s)
                    else:
                        self.assertEqual(
                            readiness["blockers"],
                            [{"code": "invalid_test_settings", "message": "下电间隔不能小于 1.1 s"}],
                        )
                        with self.assertRaisesRegex(ValueError, "1.1 s"):
                            station._require_automatic_ready()

    def test_automatic_serial_transitions_only_measure_and_record_planned_points(self):
        station = self.backend.runtime
        for kind in ("tdk", "ru", "xfr", "cotek", "az", "ch341"):
            for custom in (False, True):
                if custom and kind == "ch341":
                    continue
                with self.subTest(kind=kind, custom=custom):
                    station.configure({
                        "powerSupplyKind": kind, "selectedScriptId": "hold-points" if custom else "standard",
                        "currentPlanMode": "custom" if custom else "range",
                        "initialCurrentA": 0.25 if custom else 1, "targetCurrentA": 4.23, "currentStepA": 3,
                        "customCurrentPoints": [{"currentA": a, "dwellS": 2} for a in (1, 4, 4.23)],
                        "rampDownStepA": 5, "rampDownIntervalS": 1.1,
                    })
                    controller = _FakeController()
                    controller.require_voltage = MagicMock()
                    controller.validate_current = MagicMock()
                    station.power_supply_controller = controller
                    station.active_current_a = 0
                    settings = station._automatic_settings()
                    station.automatic.start(settings, power_meter_ready=True, spectrum_meter_ready=False)
                    self.assertEqual(station.automatic.currents, (1, 4, 4.23))
                    self.assertEqual(station.automatic.dwell_times_s, (2, 2, 2) if custom else (0, 0, 0))
                    reading = PowerMeterReading(1, 2, True, 0, 1, 2)
                    waits, measurements, bursts = [], [], []

                    def measure(*args, **kwargs):
                        measurements.append(controller.current_a)
                        return reading, None, 0, 0

                    def wait(seconds):
                        waits.append((controller.current_a, seconds))
                        return True

                    with (patch.object(station, "_wait_for_automatic_acquisition"),
                          patch.object(station, "_power_supply_command_delay", return_value=0),
                          patch.object(station, "_start_tdk_voltage_read_burst",
                                       side_effect=lambda: bursts.append(controller.current_a)),
                          patch.object(station, "_wait_automatic_duration", side_effect=wait),
                          patch.object(station, "_wait_for_automatic_stability", side_effect=measure),
                          patch.object(station, "_read_stable_point_voltage", return_value=(reading, None, 12)) as voltage,
                          patch.object(station.record_store, "queue") as queue):
                        for index, current in enumerate(station.automatic.currents):
                            station.automatic.current_index = index
                            station._run_automatic_point(index, current, settings)
                    station.power_supply_controller = None
                    station.automatic.set_state(AutomaticTestState.IDLE)
                    expected = [1, 4, 4.23]
                    self.assertEqual(measurements, expected)
                    self.assertEqual([call.args[1] for call in voltage.call_args_list], expected)
                    self.assertEqual([call.args[0].current_a for call in queue.call_args_list], expected)
                    if kind == "ch341":
                        self.assertEqual(controller.writes, expected)
                        self.assertEqual(waits, [])
                    else:
                        self.assertEqual(controller.writes, [0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4, 4.23])
                        self.assertEqual(waits, [(a, 0.2) for a in (0.5, 1.5, 2, 2.5, 3, 3.5)])
                        self.assertEqual(bursts, expected)
                        self.assertEqual((settings.ramp_down_step_a, settings.ramp_down_interval_s), (0.5, 0.2))

    def test_automatic_serial_stop_between_steps_skips_point_and_shuts_down(self):
        station = self.backend.runtime
        station.configure({"powerSupplyKind": "tdk", "selectedScriptId": "standard",
                           "initialCurrentA": 1, "targetCurrentA": 4, "currentStepA": 3})
        station.power_supply_controller = controller = _FakeController()
        settings = station._automatic_settings()
        station.automatic.start(settings, power_meter_ready=True, spectrum_meter_ready=False)
        station.automatic.current_index = 1
        station.active_current_a = controller.current_a = 1

        def stop_on_wait(seconds):
            station._automatic_stop.set()
            return True

        with (patch.object(station, "_wait_for_automatic_acquisition"),
              patch.object(station._automatic_stop, "wait", side_effect=stop_on_wait),
              patch.object(station, "_wait_for_automatic_stability") as measure,
              patch.object(station.record_store, "queue") as queue,
              patch.object(station, "_start_tdk_voltage_read_burst") as burst,
              patch("tauri_bridge.station_automatic.time.sleep")):
            with self.assertRaisesRegex(RuntimeError, "已停止"):
                station._run_automatic_point(1, 4, settings)
            station.safe_ramp_down()
        self.assertEqual(controller.writes, [1.5, 1, 0.5, 0])
        measure.assert_not_called()
        burst.assert_not_called()
        queue.assert_not_called()
        self.assertTrue(station.shutdown_confirmed)

    def test_tdk_automatic_start_and_shutdown_use_fixed_serial_ramp(self) -> None:
        station = self.backend.runtime
        controller = _FakeController()
        station.power_supply_controller = controller
        station.power_supply_kind = "tdk"
        station.configuration["powerMeterResource"] = "ASRL3::INSTR"
        station.power_meter_reader = MagicMock(is_ready=True)

        with patch("tauri_bridge.station_automatic.threading.Thread") as thread_class:
            station.start_automatic(
                {
                    "powerSupplyKind": "tdk",
                    "sn": "TDK-SHORT-RAMP",
                    "outputDir": self.temp_dir.name,
                    "powerMeterResource": "ASRL3::INSTR",
                    "selectedScriptId": "standard",
                    "rampDownStepA": 5.0,
                    "rampDownIntervalS": 0.1,
                }
            )

        thread_class.return_value.start.assert_called_once_with()
        self.assertEqual(station.automatic.settings.ramp_down_interval_s, 0.2)
        station.active_current_a = 12.0
        controller.current_a = 12.0
        station._last_power_supply_command_at = time.monotonic()

        with patch("tauri_bridge.station_automatic.time.sleep") as sleep:
            station.safe_ramp_down()

        self.assertEqual(controller.writes, [i / 2 for i in range(23, -1, -1)])
        self.assertEqual([item.args for item in sleep.call_args_list], [(0.2,)] * 23)
        self.assertFalse(controller.output_enabled)
        self.assertTrue(station.shutdown_confirmed)

    @staticmethod
    def shutdown_clock():
        now = [0.0]
        sleeps = []
        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds
        return SimpleNamespace(monotonic=lambda: now[0], sleep=sleep), now, sleeps

    def test_ch341_output_off_rechecks_residual_current_once_at_bus_cadence(self) -> None:
        station = self.backend.runtime
        station.power_supply_kind = station.configuration["powerSupplyKind"] = "ch341"
        cases = (
            ((0.07,), None),
            ((0.08,), None),
            ((0.10,), None),
            ((0.11, 0.10), None),
            ((0.11, 0.12), "0.120 A（两次回读均超出 ±0.100 A）"),
            ((0.11, RuntimeError("read failed")), "read failed"),
        )
        for automatic in (False, True):
            for readings, error in cases:
                with self.subTest(automatic=automatic, readings=readings):
                    station._clear_shutdown_result()
                    station._last_power_supply_command_at = None
                    station.active_current_a = 0
                    station.latest_power_supply_output_voltage_v = 19.94
                    controller = _FakeController()
                    station.power_supply_controller = controller
                    clock, now, _ = self.shutdown_clock()
                    read_times = []

                    def read_current():
                        value = readings[len(read_times)]
                        read_times.append(now[0])
                        if isinstance(value, Exception):
                            raise value
                        return value

                    close = station.safe_ramp_down if automatic else lambda: station.set_output({"enabled": False})
                    with patch("tauri_bridge.station_runtime.time", clock), \
                            patch.object(controller, "read_output_current", read_current), \
                            patch.object(controller, "set_output_enabled", wraps=controller.set_output_enabled) as switch:
                        if error is None:
                            close()
                            self.assertTrue(station.shutdown_output_off_confirmed)
                        else:
                            with self.assertRaises(RuntimeError) as rejected:
                                close()
                            self.assertIn(error, str(rejected.exception))
                            self.assertFalse(station.shutdown_confirmed)
                            with self.assertRaisesRegex(Exception, "下电尚未确认"):
                                station._require_output_safety()
                    switch.assert_called_once_with(False)
                    self.assertEqual(read_times, [1.1, 2.2][:len(readings)])
                    expected = readings[0] if isinstance(readings[-1], Exception) else readings[-1]
                    self.assertEqual(station.shutdown_measured_current_a, expected)
                    self.assertIsNone(station.latest_power_supply_output_voltage_v)

    def test_ramp_down_waits_for_current_to_settle_after_one_output_off(self) -> None:
        station = self.backend.runtime
        for kind in ("ru", "tdk"):
            for final in (0.0, 0.01, -0.01):
                with self.subTest(kind=kind, final=final):
                    controller = _FakeController()
                    station.power_supply_controller = controller
                    station.power_supply_kind = station.configuration["powerSupplyKind"] = kind
                    station.active_current_a = 0
                    clock, now, sleeps = self.shutdown_clock()
                    with patch("tauri_bridge.station_runtime.time", clock), \
                            patch.object(controller, "read_output_current", side_effect=[0.4, 0.1, final]) as read_current, \
                            patch.object(controller, "set_output_enabled", wraps=controller.set_output_enabled) as set_output:
                        station.safe_ramp_down()
                    self.assertEqual(controller.writes, [0.0])
                    set_output.assert_called_once_with(False)
                    self.assertEqual(read_current.call_count, 3)
                    self.assertEqual(sleeps, [0.05, 0.05])
                    self.assertAlmostEqual(now[0], 0.1)
                    self.assertTrue(station.shutdown_confirmed)
                    self.assertEqual(station.shutdown_measured_current_a, final)
                    self.assertEqual(station.latest_power_supply_output_current_a, final)

    def test_ramp_down_current_timeout_keeps_threshold_and_failure_lock(self) -> None:
        station = self.backend.runtime
        for current in (0.4, 0.010001, -0.010001):
            with self.subTest(current=current):
                controller = _FakeController()
                station.power_supply_controller = controller
                station.power_supply_kind = station.configuration["powerSupplyKind"] = "ru"
                station.active_current_a = 0
                clock, now, sleeps = self.shutdown_clock()
                with patch("tauri_bridge.station_runtime.time", clock), \
                        patch.object(controller, "read_output_current", return_value=current) as read_current, \
                        patch.object(controller, "set_output_enabled", wraps=controller.set_output_enabled) as set_output:
                    with self.assertRaisesRegex(RuntimeError, "无法确认电源输出电流已归零"):
                        station.safe_ramp_down()
                self.assertAlmostEqual(now[0], 1.0)
                self.assertGreater(read_current.call_count, 1)
                self.assertTrue(all(0 < delay <= 0.05 for delay in sleeps))
                self.assertEqual(controller.writes, [0.0])
                set_output.assert_called_once_with(False)
                self.assertFalse(station.shutdown_confirmed)
                self.assertEqual(station.shutdown_measured_current_a, current)
                with self.assertRaisesRegex(RuntimeError, "安全下电尚未确认"):
                    station._require_output_safety()

    def test_ramp_down_read_failures_and_nonfinite_values_fail_immediately(self) -> None:
        station = self.backend.runtime
        for readings in ([RuntimeError("serial read failed")], [math.nan], [math.inf], [0.4, RuntimeError("serial read failed")]):
            with self.subTest(readings=readings):
                controller = _FakeController()
                station.power_supply_controller = controller
                station.power_supply_kind = "ru"
                station.active_current_a = 0
                clock, _, sleeps = self.shutdown_clock()
                with patch("tauri_bridge.station_runtime.time", clock), \
                        patch.object(controller, "read_output_current", side_effect=readings) as read_current:
                    with self.assertRaises(RuntimeError):
                        station.safe_ramp_down()
                self.assertEqual(read_current.call_count, len(readings))
                self.assertEqual(sleeps, [0.05] if len(readings) > 1 else [])
                self.assertFalse(station.shutdown_confirmed)
                if len(readings) > 1:
                    self.assertEqual(station.shutdown_measured_current_a, 0.4)

    def test_ramp_down_failed_current_write_still_waits_after_output_off(self) -> None:
        station = self.backend.runtime
        controller = _FakeController()
        station.power_supply_controller = controller
        station.power_supply_kind = "ru"
        station.active_current_a = 0
        clock, _, sleeps = self.shutdown_clock()
        with patch("tauri_bridge.station_runtime.time", clock), \
                patch.object(controller, "set_output_current", side_effect=[RuntimeError("write failed"), None]) as set_current, \
                patch.object(controller, "read_output_current", side_effect=[0.4, 0.0]) as read_current, \
                patch.object(controller, "set_output_enabled", wraps=controller.set_output_enabled) as set_output:
            # Start with a nonzero target to exercise the ramp's write-failure branch.
            station.active_current_a = 0.5
            station.safe_ramp_down()
        self.assertEqual([call.args for call in set_current.call_args_list], [(0.0,), (0.0,)])
        set_output.assert_called_once_with(False)
        self.assertEqual(read_current.call_count, 2)
        self.assertEqual(sleeps, [0.05])
        self.assertTrue(station.shutdown_confirmed)

    def test_ramp_down_failed_output_off_never_accepts_zero_current(self) -> None:
        station = self.backend.runtime
        controller = _FakeController()
        station.power_supply_controller = controller
        station.power_supply_kind = "ru"
        station.active_current_a = 0
        with patch.object(controller, "set_output_enabled", side_effect=RuntimeError("off failed")), \
                patch.object(controller, "read_output_current", return_value=0) as read_current:
            with self.assertRaisesRegex(RuntimeError, "off failed"):
                station.safe_ramp_down()
        read_current.assert_not_called()
        self.assertFalse(station.shutdown_confirmed)

    def test_ramp_down_steps_and_intervals_unchanged_during_current_confirmation(self) -> None:
        station = self.backend.runtime
        controller = _FakeController()
        station.power_supply_controller = controller
        station.power_supply_kind = "ru"
        station.configuration.update({"rampDownStepA": 0.5, "rampDownIntervalS": 1.1})
        station.active_current_a = 1.0
        clock, _, sleeps = self.shutdown_clock()
        with patch("tauri_bridge.station_runtime.time", clock), \
                patch("tauri_bridge.station_automatic.time", clock), \
                patch.object(controller, "read_output_current", side_effect=[0.5, 0.4, 0.1, 0.0]), \
                patch.object(controller, "set_output_enabled", wraps=controller.set_output_enabled) as set_output:
            station.safe_ramp_down()
        self.assertEqual(controller.writes, [0.5, 0.0])
        self.assertEqual(sleeps, [1.1, 0.05, 0.05])
        set_output.assert_called_once_with(False)
        self.assertTrue(station.shutdown_confirmed)

    def test_automatic_start_without_connected_spectrometer_uses_power_only(self) -> None:
        station = self.backend.runtime
        station.power_supply_controller = _FakeController()
        station.configuration["powerMeterResource"] = "ASRL3::INSTR"
        station.power_meter_reader = MagicMock(is_ready=True)

        with (
            patch("tauri_bridge.station_automatic.threading.Thread") as thread_class,
            patch.object(station, "start_power_meter") as start_power_meter,
            patch.object(station, "start_spectrometer") as start_spectrometer,
        ):
            station.start_automatic(
                {
                    "sn": "NO-SPECTRUM-001",
                    "powerMeterResource": "ASRL3::INSTR",
                    "spectrometerResource": "Ocean Insight | 设备 ID 7",
                    "spectrometerDeviceId": 7,
                }
            )

        self.assertFalse(station.automatic.settings.use_spectrometer)
        station.power_meter_reader.update_stability_settings.assert_not_called()
        start_power_meter.assert_not_called()
        start_spectrometer.assert_not_called()
        thread_class.return_value.start.assert_called_once_with()

    def test_stable_duration_uses_samples_and_does_not_advance_with_snapshot_refresh(self) -> None:
        station = self.backend.runtime
        station.power_meter_reader = MagicMock(is_ready=True)
        for tick in range(7):
            elapsed = tick * 0.5
            with patch("tauri_bridge.station_runtime.time.monotonic", return_value=100.0 + elapsed):
                station._on_power_reading(PowerMeterReading(elapsed, 0.8, True, 0.001, 3.0, 0.8))
        for now in (103.0, 103.9):
            with patch("tauri_bridge.station_runtime.time.monotonic", return_value=now):
                meter = self.backend.snapshot()["devices"]["powerMeter"]
            self.assertEqual(meter["stableElapsedS"], 3)
        with patch("tauri_bridge.station_runtime.time.monotonic", return_value=106.0):
            self.assertIsNone(self.backend.snapshot()["devices"]["powerMeter"]["stableElapsedS"])
        # A new stable sample after an acquisition gap starts a new interval.
        with patch("tauri_bridge.station_runtime.time.monotonic", return_value=110.0):
            station._on_power_reading(PowerMeterReading(10.0, 0.8, True, 0.001, 3.0, 0.8))
            self.assertEqual(self.backend.snapshot()["devices"]["powerMeter"]["stableElapsedS"], 0)

    def test_stable_duration_resets_on_instability_new_generation_and_reader_stop(self) -> None:
        station = self.backend.runtime
        station.power_meter_reader = MagicMock(is_ready=True)

        def sample(elapsed: float, *, stable: bool = True, generation: int = 0) -> None:
            with patch("tauri_bridge.station_runtime.time.monotonic", return_value=100.0 + elapsed):
                station._on_power_reading(PowerMeterReading(elapsed, 0.8, stable, 0.001, 3.0, 0.8, generation))

        sample(0)
        sample(0.5)
        sample(1)
        self.assertEqual(station.power_stable_elapsed_s, 1)
        sample(1.5, stable=False)
        self.assertIsNone(station.power_stable_elapsed_s)
        sample(2)
        self.assertEqual(station.power_stable_elapsed_s, 0)
        sample(2.5)
        sample(3)
        self.assertEqual(station.power_stable_elapsed_s, 1)
        sample(3.5, generation=1)
        self.assertEqual(station.power_stable_elapsed_s, 0)
        sample(4, generation=1)
        sample(4.5, generation=1)
        self.assertEqual(station.power_stable_elapsed_s, 1)
        sample(0, generation=1)
        self.assertEqual(station.power_stable_elapsed_s, 0)
        station._on_power_finished()
        self.assertIsNone(station.power_stable_elapsed_s)
        self.assertIsNone(station.power_stable_started_elapsed_s)

    def test_snapshot_marks_old_measurements_stale_then_invalid(self) -> None:
        station = self.backend.runtime
        station.latest_power = PowerMeterReading(
            elapsed_s=1.0,
            power_w=0.8,
            stable=True,
            stable_span_w=0.01,
            stable_window_s=3.0,
            stable_median_w=0.8,
        )
        station.latest_power_received_monotonic_s = 99.5
        station.latest_power_sampled_at_utc = "2026-08-23T01:00:00.000+00:00"
        station.power_meter_reader = MagicMock(is_ready=True)

        with patch("tauri_bridge.station_runtime.time.monotonic", return_value=100.0):
            live = self.backend.snapshot({"view": "automatic"})["devices"]["powerMeter"]
        self.assertEqual(live["quality"], "live")
        self.assertEqual(live["ageMs"], 0)

        station.power_meter_reader = None
        with patch("tauri_bridge.station_runtime.time.monotonic", return_value=100.0):
            stale = self.backend.snapshot({"view": "automatic"})["devices"]["powerMeter"]
        self.assertEqual(stale["quality"], "stale")

        with patch("tauri_bridge.station_runtime.time.monotonic", return_value=110.0):
            invalid = self.backend.snapshot({"view": "automatic"})["devices"]["powerMeter"]
        self.assertEqual(invalid["quality"], "invalid")

    def test_saturated_measurement_is_not_reported_live(self) -> None:
        with patch("tauri_bridge.station_runtime.time.monotonic", return_value=10.0):
            freshness = self.backend.runtime.measurement_freshness(
                received_at_monotonic_s=9.9,
                sampled_at_utc="2026-08-23T01:00:00.000+00:00",
                running=True,
                interval_ms=200.0,
                valid=True,
                saturated=True,
            )

        self.assertEqual(freshness["quality"], "saturated")

    def test_tdk_discovery_publishes_progress_before_it_finishes(self) -> None:
        started = threading.Event()
        release = threading.Event()
        self.backend.dispatch("app.configure", {"stationId": "1", "powerSupplyKind": "tdk"})

        def list_resources() -> list[str]:
            started.set()
            release.wait(timeout=2)
            return ["ASRL7::INSTR"]

        with (
            patch("tauri_bridge.device_discovery.list_tdk_serial_resources", side_effect=list_resources),
            patch("tauri_bridge.device_discovery.probe_tdk_serial_resource", return_value=True),
        ):
            self.backend.dispatch("device.refresh", {"stationId": "1", "device": "powerSupply"})
            self.assertTrue(started.wait(timeout=1))
            scanning = self.backend.snapshot({"stationId": "1"})["devices"]["powerSupply"]
            self.assertTrue(scanning["detecting"])
            self.assertEqual(scanning["detail"], "正在枚举 TDK RS232 串口")
            with patch("tauri_bridge.station_runtime.TdkLambdaPowerSupply") as driver:
                for workflow in ("manual", "automatic"):
                    with self.subTest(workflow=workflow), self.assertRaisesRegex(RuntimeError, "正在识别"):
                        self.backend.dispatch("powerSupply.connect", {"workflow": workflow})
                driver.assert_not_called()

            release.set()
            deadline = time.monotonic() + 1
            while self.backend.snapshot({"stationId": "1"})["devices"]["powerSupply"]["detecting"] and time.monotonic() < deadline:
                time.sleep(0.01)

        snapshot = self.backend.snapshot({"stationId": "1"})
        completed = snapshot["devices"]["powerSupply"]
        self.assertFalse(completed["detecting"])
        self.assertEqual(completed["detail"], "识别完成：发现 1 个 TDK 串口")
        self.assertFalse(completed["connected"])
        self.assertEqual(snapshot["configuration"]["tdkResource"], "ASRL7::INSTR")
        self.assertEqual(self.backend.settings.get("runtime/configuration")["tdkResource"], "ASRL7::INSTR")

    def test_tdk_scan_keeps_port_reserved_after_baud_change_until_thread_finishes(self) -> None:
        self.backend.dispatch("app.configure", {
            "powerSupplyKind": "tdk", "tdkBaudRate": 9600, "tdkResource": "ASRL9::INSTR",
        })
        started = threading.Event()
        release = threading.Event()

        def probe(*args, **kwargs):
            started.set()
            release.wait(2)
            return True

        with (
            patch("tauri_bridge.device_discovery.list_tdk_serial_resources", return_value=["ASRL7::INSTR"]),
            patch("tauri_bridge.device_discovery.probe_tdk_serial_resource", side_effect=probe),
            patch("tauri_bridge.station_runtime.TdkLambdaPowerSupply") as driver,
        ):
            self.backend.dispatch("device.refresh", {"device": "powerSupply"})
            thread = self.backend.power_supply_detect_thread
            try:
                self.assertTrue(started.wait(1))
                self.backend.dispatch("app.configure", {"tdkBaudRate": 115200})
                with self.assertRaisesRegex(RuntimeError, "正在识别"):
                    self.backend.dispatch("powerSupply.connect", {})
                driver.assert_not_called()
            finally:
                release.set()
                self.assertTrue(thread.wait(1000))
            driver.return_value.connect_device.return_value = (True, "TDK")
            driver.return_value.read_output_current.return_value = 0.0
            self.backend.dispatch("powerSupply.connect", {})
            driver.assert_called_once_with("ASRL9::INSTR", baud_rate=115200)
            driver.return_value.set_output_enabled.assert_not_called()

    def test_tdk_failed_scan_start_releases_port(self) -> None:
        self.backend.dispatch("app.configure", {"powerSupplyKind": "tdk", "tdkResource": "ASRL7::INSTR"})
        with patch("tauri_bridge.device_discovery._DeviceDiscoveryThread.start", side_effect=RuntimeError("start failed")):
            with self.assertRaisesRegex(RuntimeError, "start failed"):
                self.backend.dispatch("device.refresh", {"device": "powerSupply"})
        self.assertIsNone(self.backend.power_supply_detect_thread)
        with patch("tauri_bridge.station_runtime.TdkLambdaPowerSupply") as driver:
            driver.return_value.connect_device.return_value = (True, "TDK")
            driver.return_value.read_output_current.return_value = 0.0
            self.backend.dispatch("powerSupply.connect", {})
            driver.assert_called_once()

    def test_tdk_discovery_keeps_selected_port_when_multiple_supplies_answer(self) -> None:
        multiple = ["ASRL7::INSTR", "ASRL9::INSTR"]
        for ports, selected in (
            (multiple, ""),
            (multiple, "ASRL9::INSTR"),
            (multiple, "ASRL5::INSTR"),
            ([], "ASRL9::INSTR"),
        ):
            with (
                self.subTest(ports=ports, selected=selected),
                patch("tauri_bridge.device_discovery.list_tdk_serial_resources", return_value=ports),
                patch("tauri_bridge.device_discovery.probe_tdk_serial_resource", return_value=True),
            ):
                self.backend.dispatch("app.configure", {"powerSupplyKind": "tdk", "tdkResource": selected})
                self.backend.dispatch("device.refresh", {"device": "powerSupply"})
                deadline = time.monotonic() + 1
                while self.backend.power_supply_detect_thread is not None and time.monotonic() < deadline:
                    time.sleep(0.01)
                snapshot = self.backend.snapshot()
                self.assertEqual(snapshot["devices"]["powerSupply"]["resources"], ports)
                self.assertEqual(snapshot["configuration"]["tdkResource"], selected)

    def test_tdk_discovery_excludes_power_meter_and_keeps_only_verified_supply(self) -> None:
        self.backend.dispatch("app.configure", {
            "stationId": "1", "powerSupplyKind": "tdk", "tdkBaudRate": 9600, "tdkResource": "ASRL9::INSTR",
        })
        self.backend.power_meter_options = [
            PowerMeterOption(
                resource="ASRL3::INSTR",
                device_type="Caihuang CHLP-P",
                detail="COM3",
                driver_kind="caihuang",
            )
        ]

        def probe(resource: str, *, baud_rate: int = 115200) -> bool:
            return resource == "ASRL9::INSTR" and baud_rate == 9600

        with (
            patch(
                "tauri_bridge.device_discovery.list_tdk_serial_resources",
                return_value=["ASRL3::INSTR", "ASRL7::INSTR", "ASRL9::INSTR"],
            ),
            patch(
                "tauri_bridge.device_discovery.probe_tdk_serial_resource",
                side_effect=probe,
            ) as probe_resource,
        ):
            self.backend.dispatch("device.refresh", {"stationId": "1", "device": "powerSupply"})
            deadline = time.monotonic() + 1
            while (
                self.backend.snapshot({"stationId": "1"})["devices"]["powerSupply"]["detecting"]
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)

        supply = self.backend.snapshot({"stationId": "1"})["devices"]["powerSupply"]
        self.assertEqual(supply["resources"], ["ASRL9::INSTR"])
        self.assertEqual(
            [(call.args[0], call.kwargs["baud_rate"]) for call in probe_resource.call_args_list],
            [("ASRL7::INSTR", 9600), ("ASRL9::INSTR", 9600)],
        )
        with patch("tauri_bridge.station_runtime.TdkLambdaPowerSupply") as driver:
            driver.return_value.connect_device.return_value = (True, "TDK GEN80-42")
            driver.return_value.read_output_current.return_value = 0.0
            connected = self.backend.dispatch("powerSupply.connect", {})
            driver.assert_called_once_with("ASRL9::INSTR", baud_rate=9600)
            driver.return_value.set_output_enabled.assert_not_called()
            self.assertTrue(connected["devices"]["powerSupply"]["connected"])
            with self.assertRaisesRegex(ValueError, "断开电源"):
                self.backend.dispatch("app.configure", {"tdkBaudRate": 19200})
        self.backend.runtime.power_supply_controller = None

    def test_test_stage_label_is_metadata_including_numeric_labels(self) -> None:
        for label in ("熔接前", "2"):
            self.backend.dispatch("app.configure", {"station": label, "sn": "SN-LEGACY"})
            self.assertEqual(self.backend.runtime.configuration["station"], label)
            self.assertEqual(self.backend.runtime.configuration["sn"], "SN-LEGACY")

    def test_notice_keeps_machine_readable_code_without_station_routing(self) -> None:
        self.backend.runtime.notify("warning", "光谱饱和", "请调整光路", code="spectrum_saturation")
        notice = self.backend.snapshot()["backend"]["notices"][-1]
        self.assertNotIn("stationId", notice)
        self.assertEqual(notice["code"], "spectrum_saturation")
        self.assertEqual(notice["title"], "光谱饱和")

    def test_successive_sessions_reserve_unique_workbook_paths(self) -> None:
        station = self.backend.runtime
        station.configuration.update({"outputDir": self.temp_dir.name, "sn": "SAME-SN", "station": "熔接前"})
        settings = AutomaticTestSettings()
        station.automatic.start(settings, power_meter_ready=False, spectrum_meter_ready=False)
        with patch("tauri_bridge.station_automatic.datetime") as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 8, 18, 12, 34, 0)
            first_path = station._begin_recording_session(settings)
            station._close_automatic_sample_recorder()
            second_path = station._begin_recording_session(settings)
            station._close_automatic_sample_recorder()
        self.assertNotEqual(first_path, second_path)
        self.assertEqual(second_path.stem, first_path.stem + "_02")

    def test_fresh_runtime_has_no_preselected_hardware(self) -> None:
        config = self.backend.runtime.configuration
        for key in ("ch341SelectedLocationPath", "tdkResource", "powerMeterResource", "spectrometerResource"):
            self.assertEqual(config[key], "")
        self.assertEqual(config["ch341PortBindings"], [])
        self.assertIsNone(config["spectrometerDeviceId"])

    def test_spectrum_x_axis_locks_to_stable_peak_like_main(self) -> None:
        station = self.backend.runtime
        for peak_nm in (976.0, 976.1, 976.2, 976.3):
            station._update_spectrum_center_lock(
                SpectrometerReading(peak_nm, peak_nm + 0.05, 0.4)
            )
            self.assertIsNone(station.spectrum_center_locked_nm)

        station._update_spectrum_center_lock(
            SpectrometerReading(976.4, 976.45, 0.4)
        )

        snapshot = self.backend.snapshot({"view": "automatic"})
        spectrum_window = snapshot["devices"]["spectrometer"]["spectrumWindow"]
        self.assertAlmostEqual(spectrum_window["centerNm"], 976.2)
        self.assertEqual(spectrum_window["halfRangeNm"], 20.0)

        station.reset_charts()
        self.assertIsNone(station.spectrum_center_locked_nm)

    def test_chart_reset_does_not_touch_pd_revision(self) -> None:
        station = self.backend.runtime
        station.series_revisions["pd"] = 7

        station.reset_charts()

        self.assertEqual(station.series_revisions["pd"], 7)

    def test_legacy_configuration_migrates_station_one_once(self) -> None:
        settings = JsonSettings(Path(self.temp_dir.name) / "legacy-settings.json")
        settings.update({
            "runtime/configuration": {"sn": "STALE-FALLBACK"},
            "runtime/stations": {
                "1": {
                    "sn": "KEEP-SN", "station": "熔接前",
                    "powerMeterResource": "ASRL3::INSTR", "powerMeterDriverKind": "coherent",
                    "spectrometerDeviceId": 5, "integrationTimeUs": 12345,
                    "ch341SelectedLocationPath": "STALE-USB-PATH",
                },
                "2": {"sn": "DISCARD-SN", "spectrometerDeviceId": 7},
            },
            "shipping_report/pole/custom_fields": ["keep-field"],
        })
        backend = HeadlessBackend(settings)
        try:
            config = backend.runtime.configuration
            self.assertEqual(config["sn"], "KEEP-SN")
            self.assertEqual(config["station"], "熔接前")
            self.assertEqual(config["powerMeterResource"], "ASRL3::INSTR")
            self.assertEqual(config["powerMeterDriverKind"], "coherent")
            self.assertEqual(config["spectrometerDeviceId"], 5)
            self.assertEqual(config["integrationTimeUs"], 12345)
            self.assertEqual(config["ch341SelectedLocationPath"], "")
            self.assertIsNone(settings.get("runtime/stations"))
            self.assertEqual(settings.get("shipping_report/pole/custom_fields"), ["keep-field"])
            backend.dispatch("app.configure", {"sn": "NEW-SN"})
        finally:
            backend.export_worker.graceful_stop(timeout_s=5.0)
        restarted = HeadlessBackend(JsonSettings(settings.path))
        try:
            self.assertEqual(restarted.runtime.configuration["sn"], "NEW-SN")
            self.assertEqual(restarted.runtime.configuration["spectrometerDeviceId"], 5)
        finally:
            restarted.export_worker.graceful_stop(timeout_s=5.0)

    def test_legacy_migration_preserves_settings_when_atomic_write_fails(self) -> None:
        settings = JsonSettings(Path(self.temp_dir.name) / "failed-migration.json")
        original = {"runtime/stations": {"1": {"sn": "KEEP"}, "2": {"sn": "OLD"}}}
        settings.update(original)
        original_bytes = settings.path.read_bytes()
        with patch.object(settings, "flush", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                HeadlessBackend(settings)
        self.assertEqual(settings.path.read_bytes(), original_bytes)
        self.assertEqual(settings.get("runtime/stations"), original["runtime/stations"])
        self.assertIsNone(settings.get("runtime/configuration"))

    def test_legacy_migration_uses_main_configuration_when_station_one_is_missing(self) -> None:
        settings = JsonSettings(Path(self.temp_dir.name) / "fallback-migration.json")
        settings.update({
            "runtime/configuration": {"sn": "KEEP", "station": "出厂测试"},
            "runtime/stations": {"2": {"sn": "DO-NOT-ADOPT"}},
        })
        backend = HeadlessBackend(settings)
        try:
            self.assertEqual(backend.runtime.configuration["sn"], "KEEP")
            self.assertEqual(backend.runtime.configuration["station"], "出厂测试")
            self.assertIsNone(settings.get("runtime/stations"))
        finally:
            backend.export_worker.graceful_stop(timeout_s=5.0)

    def test_loaded_power_meter_identity_is_normalized_and_restored(self) -> None:
        settings = JsonSettings(Path(self.temp_dir.name) / "ophir-settings.json")
        settings.set(
            "runtime/stations",
            {
                "1": {
                    "powerMeterResource": "Ophir USB | OPHIR::USB::3103403 | USB SN 3103403",
                    "powerMeterDriverKind": "caihuang",
                }
            },
        )
        backend = HeadlessBackend(settings)
        try:
            config = backend.runtime.configuration
            self.assertEqual(config["powerMeterResource"], "OPHIR::USB::3103403")
            self.assertEqual(config["powerMeterDriverKind"], "ophir")
            persisted = settings.get("runtime/configuration")
            self.assertEqual(persisted["powerMeterResource"], "OPHIR::USB::3103403")
            self.assertEqual(persisted["powerMeterDriverKind"], "ophir")
        finally:
            backend.export_worker.graceful_stop(timeout_s=5.0)

    def test_configuring_ophir_resource_synchronizes_driver_kind(self) -> None:
        self.backend.power_meter_options = [
            PowerMeterOption(
                resource="OPHIR::USB::METER123",
                device_type="Ophir USB",
                detail="USB 表头 SN METER123 | 探头 SN PROBE456",
                driver_kind="ophir",
                serial_number="PROBE456",
            )
        ]
        self.backend.dispatch(
            "app.configure",
            {
                "stationId": "1",
                "powerMeterResource": (
                    "Ophir USB | OPHIR::USB::METER123 | "
                    "USB 表头 SN METER123 | 探头 SN PROBE456"
                ),
            },
        )

        config = self.backend.runtime.configuration
        self.assertEqual(config["powerMeterResource"], "OPHIR::USB::METER123")
        self.assertEqual(config["powerMeterDriverKind"], "ophir")
        self.assertEqual(config["powerMeterSerialNumber"], "PROBE456")

    def test_power_meter_gain_is_restored_only_for_the_same_serial_number(self) -> None:
        meter_a = PowerMeterOption(
            resource="ASRL3::INSTR",
            device_type="Caihuang CHLP-P",
            detail="OK | 增益身份：探头 SN PROBE-A",
            serial_number="PROBE-A",
        )
        meter_b = PowerMeterOption(
            resource="ASRL7::INSTR",
            device_type="Caihuang CHLP-P",
            detail="OK | 增益身份：探头 SN PROBE-B",
            serial_number="PROBE-B",
        )
        self.backend.power_meter_options = [meter_a, meter_b]

        self.backend.dispatch("app.configure", {"powerMeterResource": meter_a.resource})
        self.backend.dispatch(
            "powerMeter.profile.create",
            {
                "driverKind": "caihuang", "serialNumber": "PROBE-A",
                "name": "Probe A", "softwareGain": 1.23, "wavelengthNm": 976.0,
            },
        )
        self.backend.dispatch(
            "app.configure",
            {"stationId": "1", "powerMeterResource": meter_b.resource},
        )
        self.assertEqual(self.backend.runtime.configuration["softwareGain"], 1.0)

        self.backend.dispatch(
            "powerMeter.profile.create",
            {
                "driverKind": "caihuang", "serialNumber": "PROBE-B",
                "name": "Probe B", "softwareGain": 0.98, "wavelengthNm": 977.0,
            },
        )
        self.backend.dispatch(
            "app.configure",
            {"stationId": "1", "powerMeterResource": meter_a.resource},
        )
        config = self.backend.runtime.configuration
        self.assertEqual(config["powerMeterSerialNumber"], "PROBE-A")
        self.assertEqual(config["softwareGain"], 1.23)

    def test_full_frontend_config_restores_gain_when_only_meter_changes(self) -> None:
        meter_a = PowerMeterOption(
            resource="ASRL7::INSTR",
            device_type="Caihuang CHLP-P",
            detail="OK | 增益身份：探头 SN W500-CB-40",
            driver_kind="caihuang",
            serial_number="W500-CB-40",
        )
        meter_b = PowerMeterOption(
            resource="ASRL6::INSTR",
            device_type="LaserPoint",
            detail="探头 SN 222483",
            driver_kind="laserpoint",
            serial_number="222483",
        )
        self.backend.power_meter_options = [meter_a, meter_b]

        self.backend.dispatch("app.configure", {"powerMeterResource": meter_a.resource})
        self.backend.dispatch(
            "powerMeter.profile.create",
            {
                "driverKind": "caihuang", "serialNumber": "W500-CB-40",
                "name": "Meter A", "softwareGain": 1.04, "wavelengthNm": 976.0,
            },
        )
        self.backend.dispatch("app.configure", {"powerMeterResource": meter_b.resource})
        self.backend.dispatch(
            "powerMeter.profile.create",
            {
                "driverKind": "laserpoint", "serialNumber": "222483",
                "name": "Meter B", "softwareGain": 0.97, "wavelengthNm": 977.0,
            },
        )
        self.backend.dispatch(
            "app.configure",
            {"stationId": "1", "powerMeterResource": meter_a.resource},
        )

        profiles = {
            item["resource"]: item
            for item in self.backend.snapshot({"stationId": "1"})["devices"]["powerMeter"]["resourceProfiles"]
        }
        profile_a = self.backend.power_meter_profiles.selected(
            profiles[meter_a.resource]["coefficientLibrary"]
        )
        profile_b = self.backend.power_meter_profiles.selected(
            profiles[meter_b.resource]["coefficientLibrary"]
        )
        self.assertEqual(profile_a["softwareGain"], 1.04)
        self.assertEqual(profile_b["softwareGain"], 0.97)
        self.assertEqual(profiles[meter_b.resource]["serialNumber"], "222483")

        frontend_payload = dict(self.backend.runtime.configuration)
        frontend_payload.update(
            {"stationId": "1", "powerMeterResource": meter_b.resource}
        )
        self.assertEqual(frontend_payload["softwareGain"], 1.04)

        self.backend.dispatch("app.configure", frontend_payload)

        config = self.backend.runtime.configuration
        self.assertEqual(config["powerMeterDriverKind"], "laserpoint")
        self.assertEqual(config["powerMeterSerialNumber"], "222483")
        self.assertEqual(config["softwareGain"], 0.97)
        selected = self.backend.power_meter_profiles.selected(
            self.backend.device_profiles["powerMeters"]["laserpoint:222483"]
        )
        self.assertEqual(selected["softwareGain"], 0.97)

    def test_full_frontend_config_cannot_write_gain_while_switching_meter(self) -> None:
        meter_a = PowerMeterOption(
            resource="ASRL7::INSTR",
            device_type="Caihuang CHLP-P",
            detail="OK | 增益身份：探头 SN W500-CB-40",
            driver_kind="caihuang",
            serial_number="W500-CB-40",
        )
        meter_b = PowerMeterOption(
            resource="ASRL6::INSTR",
            device_type="LaserPoint",
            detail="探头 SN 222483",
            driver_kind="laserpoint",
            serial_number="222483",
        )
        self.backend.power_meter_options = [meter_a, meter_b]
        self.backend.dispatch("app.configure", {"powerMeterResource": meter_a.resource})
        self.backend.dispatch(
            "powerMeter.profile.create",
            {
                "driverKind": "caihuang", "serialNumber": "W500-CB-40",
                "name": "Meter A", "softwareGain": 1.04, "wavelengthNm": 976.0,
            },
        )

        frontend_payload = dict(self.backend.runtime.configuration)
        frontend_payload.update(
            {
                "stationId": "1",
                "powerMeterResource": meter_b.resource,
                "softwareGain": 1.08,
            }
        )
        self.backend.dispatch("app.configure", frontend_payload)

        config = self.backend.runtime.configuration
        self.assertEqual(config["powerMeterSerialNumber"], "222483")
        self.assertEqual(config["softwareGain"], 1.0)
        selected = self.backend.power_meter_profiles.selected(
            self.backend.device_profiles["powerMeters"]["laserpoint:222483"]
        )
        self.assertEqual(selected["softwareGain"], 1.0)

    def test_remembered_serial_rebinds_power_meter_to_its_current_port(self) -> None:
        station = self.backend.runtime
        station.configuration.update(
            {
                "powerMeterResource": "ASRL3::INSTR",
                "powerMeterDriverKind": "caihuang",
                "powerMeterSerialNumber": "PROBE-A",
                "softwareGain": 1.0,
            }
        )
        self.backend.device_profiles["powerMeters"]["caihuang:PROBE-A"] = {
            "serialNumber": "PROBE-A",
            "driverKind": "caihuang",
            "softwareGain": 1.37,
        }
        moved_meter = PowerMeterOption(
            resource="ASRL11::INSTR",
            device_type="Caihuang CHLP-P",
            detail="OK | 增益身份：探头 SN PROBE-A",
            serial_number="PROBE-A",
        )

        self.backend.discovery._rebind_remembered_power_meters([moved_meter])

        self.assertEqual(station.configuration["powerMeterResource"], "ASRL11::INSTR")
        self.assertEqual(station.configuration["softwareGain"], 1.37)

    def test_ophir_probe_gain_survives_a_meter_head_change(self) -> None:
        station = self.backend.runtime
        station.configuration.update(
            {
                "powerMeterResource": "OPHIR::USB::OLD-METER",
                "powerMeterDriverKind": "ophir",
                "powerMeterSerialNumber": "PROBE-009",
                "softwareGain": 1.0,
            }
        )
        self.backend.device_profiles["powerMeters"]["ophir:PROBE-009"] = {
            "serialNumber": "PROBE-009",
            "driverKind": "ophir",
            "softwareGain": 0.87,
        }
        same_probe_on_new_meter = PowerMeterOption(
            resource="OPHIR::USB::NEW-METER",
            device_type="Ophir USB",
            detail="USB 表头 SN NEW-METER | 探头 SN PROBE-009",
            driver_kind="ophir",
            serial_number="PROBE-009",
        )

        self.backend.discovery._rebind_remembered_power_meters([same_probe_on_new_meter])

        self.assertEqual(station.configuration["powerMeterResource"], "OPHIR::USB::NEW-METER")
        self.assertEqual(station.configuration["powerMeterSerialNumber"], "PROBE-009")
        self.assertEqual(station.configuration["softwareGain"], 0.87)

    def test_remembered_spectrometer_serial_rebinds_new_oceandirect_id(self) -> None:
        station = self.backend.runtime
        station.configuration.update(
            {
                "spectrometerResource": "Ocean Insight | 设备 ID 5 | SN OCEAN-A",
                "spectrometerDeviceId": 5,
                "spectrometerSerialNumber": "OCEAN-A",
            }
        )
        resources = [
            {
                "label": "Ocean Insight | 设备 ID 19 | SN OCEAN-A",
                "deviceId": 19,
                "serialNumber": "OCEAN-A",
            }
        ]

        self.backend.discovery._rebind_remembered_spectrometers(resources)

        self.assertEqual(station.configuration["spectrometerDeviceId"], 19)
        self.assertEqual(station.configuration["spectrometerResource"], resources[0]["label"])

    def test_startup_restores_remembered_devices_and_scans_spectrometer(self) -> None:
        station = self.backend.runtime
        station.configuration.update(
            {
                "powerMeterResource": "ASRL8::INSTR",
                "powerMeterDriverKind": "coherent",
                "powerMeterSerialNumber": "PROBE-B",
                "spectrometerResource": "Ocean Insight | 设备 ID 5 | SN OCEAN-B",
                "spectrometerDeviceId": 5,
                "spectrometerSerialNumber": "OCEAN-B",
            }
        )

        with (
            patch.object(self.backend.discovery, "_refresh_power_meter") as refresh_power_meter,
            patch.object(self.backend.discovery, "_refresh_spectrometer") as refresh_spectrometer,
        ):
            self.backend.start_remembered_device_discovery()

        refresh_power_meter.assert_not_called()
        refresh_spectrometer.assert_called_once_with()
        self.assertEqual(len(self.backend.power_meter_options), 1)
        self.assertEqual(self.backend.power_meter_options[0].serial_number, "PROBE-B")
        self.assertEqual(
            self.backend.spectrometer_resources,
            [
                {
                    "label": "Ocean Insight | 设备 ID 5 | SN OCEAN-B",
                    "deviceId": 5,
                    "serialNumber": "OCEAN-B",
                }
            ],
        )

    def test_hardware_commands_use_single_runtime_and_accept_legacy_station_one(self) -> None:
        controller = _FakeController()
        self.backend.runtime.power_supply_controller = controller
        self.backend.runtime.power_supply_kind = "tdk"
        self.backend.dispatch("powerSupply.setCurrent", {"currentA": 3.0})
        self.backend.dispatch("powerSupply.setCurrent", {"stationId": "1", "currentA": 6.0})
        self.assertEqual(controller.writes, [3.0, 6.0])
        self.assertEqual(self.backend.runtime.active_current_a, 6.0)

    def test_tdk_output_is_not_enabled_until_zero_current_is_verified(self) -> None:
        station = self.backend.runtime
        controller = MagicMock()
        controller.is_connected = True
        controller.output_enabled = False
        controller.read_output_current.return_value = 0.25
        station.power_supply_kind = "tdk"
        station.power_supply_controller = controller

        with self.assertRaisesRegex(RuntimeError, "电流未归零"):
            station.set_output({"enabled": True})

        controller.set_output_current.assert_called_once_with(0.0)
        controller.set_output_enabled.assert_not_called()

    def test_failed_disconnect_keeps_controller_state_for_retry(self) -> None:
        station = self.backend.runtime
        controller = MagicMock()
        controller.is_connected = True
        controller.disconnect_device.return_value = False
        controller.read_output_current.return_value = 0.0
        station.power_supply_controller = controller

        with self.assertRaisesRegex(RuntimeError, "无法确认设备已经断开"):
            station.disconnect_power_supply()

        self.assertIs(station.power_supply_controller, controller)

    def test_ch341_does_not_create_or_write_second_samples(self) -> None:
        station = self.backend.runtime
        controller = MagicMock()
        controller.is_connected = True
        station.power_supply_kind = "ch341"
        station.power_supply_controller = controller
        station.automatic_sample_recorder = MagicMock()
        recorder = station.automatic_sample_recorder

        station._write_automatic_second_sample(
            point_index=2,
            elapsed_s=1.0,
            target_current_a=4.0,
        )

        controller.read_output_current.assert_not_called()
        controller.read_output_voltage.assert_not_called()
        recorder.write.assert_not_called()

    def test_ch341_manual_reads_share_the_command_interval_guard(self) -> None:
        station = self.backend.runtime
        controller = MagicMock()
        controller.is_connected = True
        station.power_supply_kind = "ch341"
        station.power_supply_controller = controller
        station._last_power_supply_command_at = time.monotonic()

        with self.assertRaisesRegex(RuntimeError, "电源命令过快"):
            station.read_power_supply({"value": "outputVoltage"})

        controller.read_output_voltage.assert_not_called()

    def test_acquisition_failure_pauses_and_retries_current_point(self) -> None:
        station = self.backend.runtime
        station.configuration["outputDir"] = self.temp_dir.name
        station.configuration["sn"] = "AUTO-RETRY"
        station.automatic.start(
            AutomaticTestSettings(use_spectrometer=False),
            power_meter_ready=True,
            spectrum_meter_ready=False,
        )
        station.automatic.set_state(AutomaticTestState.WAITING_STABLE)
        station._begin_recording_session(station.automatic.settings)

        station._on_power_failed("serial timeout")

        self.assertEqual(station.automatic.state, AutomaticTestState.PAUSED)
        self.assertFalse(station._automatic_stop.is_set())
        attempts = station.record_store.list_attempts(
            station.record_store.current_session.session_id
        )
        self.assertEqual(attempts[-1].validity, AttemptValidity.DEVICE_ERROR)
        station.power_meter_reader = MagicMock(is_ready=True)
        station.resume_automatic()
        with self.assertRaises(AutomaticPointRetry):
            station._await_automatic_resume()

    def test_manual_stable_point_can_be_saved_to_excel(self) -> None:
        station = self.backend.runtime
        station.configuration.update(
            {
                "outputDir": self.temp_dir.name,
                "sn": "MANUAL-DRAFT",
                "station": "暂存站",
            }
        )
        station.active_current_a = 2.0
        station.recorded_manual_stable_current_a = 2.0
        station.recorded_manual_stability_generation = 3
        station.power_meter_reader = MagicMock(is_ready=True)
        station.latest_power_received_monotonic_s = time.monotonic()
        station.latest_power = PowerMeterReading(
            elapsed_s=5.0,
            power_w=4.0,
            stable=True,
            stable_span_w=0.02,
            stable_window_s=3.0,
            stable_median_w=4.0,
            stability_generation=3,
        )

        station._record_manual_voltage_point(10.0)

        self.assertAlmostEqual(station.efficiency_points[2.0], 20.0)
        snapshot = self.backend.snapshot({"view": "manual"})
        self.assertEqual(snapshot["manualTest"]["pendingCount"], 1)
        selected_output_dir = Path(self.temp_dir.name) / "selected"
        station.configuration.update(
            {
                "outputDir": str(selected_output_dir),
                "sn": "MANUAL-01",
                "station": "老化站 1",
            }
        )
        result = self.backend.dispatch("manual.saveExcel", {"stationId": "1"})
        output_path = Path(result["outputPath"])
        self.assertTrue(output_path.exists())
        self.assertEqual(output_path.parent, selected_output_dir / "MANUAL-01" / "老化站 1")
        self.assertEqual(station.record_store.current_session.sn, "MANUAL-01")
        self.assertEqual(station.record_store.current_session.station, "老化站 1")
        self.assertIsNotNone(station.record_store.current_session.ended_at_utc)
        self.assertEqual(station.record_store.snapshot()[0].test_station, "老化站 1")
        self.assertEqual(station.record_store.unsaved_records(), ())

    def test_power_supply_read_returns_snapshot_and_only_reads_requested_value(self) -> None:
        station = self.backend.runtime
        controller = MagicMock()
        controller.is_connected = True
        controller.output_enabled = False
        controller.read_output_current.return_value = 4.56
        station.power_supply_controller = controller

        snapshot = self.backend.dispatch(
            "powerSupply.read",
            {"stationId": "1", "value": "outputCurrent"},
        )

        self.assertIn("devices", snapshot)
        self.assertTrue(snapshot["devices"]["powerSupply"]["connected"])
        controller.read_output_current.assert_called_once_with()
        controller.read_output_voltage.assert_not_called()
        self.assertEqual(station.latest_power_supply_output_current_a, 4.56)
        self.assertEqual(snapshot["devices"]["powerSupply"]["outputCurrentA"], 4.56)
        self.assertEqual(snapshot["backend"]["notices"][-1]["message"], "输出电流：4.56 A")

    def test_automatic_measurement_rejects_samples_from_previous_setpoint(self) -> None:
        station = self.backend.runtime
        reader = MagicMock()
        reader.reset_stability_window.return_value = 7
        station.power_meter_reader = reader
        station.latest_power = PowerMeterReading(
            elapsed_s=1.0,
            power_w=0.11457,
            stable=True,
            stable_span_w=0.0,
            stable_window_s=3.0,
            stable_median_w=0.11457,
            stability_generation=6,
        )
        station.latest_spectrum = SimpleNamespace(
            saturation=SimpleNamespace(saturated=False)
        )
        station.spectrum_revision = 12

        generation, spectrum_revision = station._begin_automatic_measurement_window(2.0)

        self.assertEqual(station._power_point.generation, 7)
        reader.reset_stability_window.assert_called_once_with()
        self.assertEqual((generation, spectrum_revision), (7, 12))
        self.assertIsNone(
            station._fresh_automatic_measurement(
                stability_generation=generation,
                spectrum_revision=spectrum_revision,
                use_spectrometer=True,
            )
        )

        station.latest_power = PowerMeterReading(
            elapsed_s=1.1,
            power_w=0.2,
            stable=True,
            stable_span_w=0.0,
            stable_window_s=3.0,
            stable_median_w=0.2,
            stability_generation=7,
        )
        self.assertIsNone(
            station._fresh_automatic_measurement(
                stability_generation=generation,
                spectrum_revision=spectrum_revision,
                use_spectrometer=True,
            )
        )

        station.spectrum_revision = 13
        station.latest_wavelength_stable = True
        measurement = station._fresh_automatic_measurement(
            stability_generation=generation,
            spectrum_revision=spectrum_revision,
            use_spectrometer=True,
        )

        self.assertIsNotNone(measurement)
        reading, frame = measurement
        self.assertEqual(reading.power_w, 0.2)
        self.assertIs(frame, station.latest_spectrum)

    def test_power_efficiency_curve_uses_stability_window_median_like_main(self) -> None:
        station = self.backend.runtime
        reading = PowerMeterReading(
            elapsed_s=1.0,
            power_w=0.123,
            stable=True,
            stable_span_w=0.01,
            stable_window_s=3.0,
            stable_median_w=0.115,
            stability_generation=1,
        )

        self.assertEqual(station._stable_power_w(reading), 0.115)

    def test_ch341_reads_use_the_same_four_operations_as_main(self) -> None:
        station = self.backend.runtime

        class Ch341Controller:
            is_connected = True
            output_enabled = True

            def __init__(self) -> None:
                self.commands: list[list[int]] = []
                self.responses = iter(
                    (
                        [0, 0, 24, 68],
                        [0, 0, 12, 34],
                        [0x5A, 0x28, 4, 56],
                        [0, 0, 37, 25],
                    )
                )

            def i2c_write_read(
                self,
                _address: int,
                command: list[int],
                _read_length: int,
            ) -> tuple[bool, list[int]]:
                self.commands.append(command)
                return True, next(self.responses)

        controller = Ch341Controller()
        station.power_supply_controller = controller
        station.power_supply_kind = "ch341"

        for value_name in ("inputVoltage", "outputVoltage", "outputCurrent", "temperature"):
            # This test verifies the command bytes independently; command-rate
            # enforcement is covered by a dedicated regression test below.
            station._last_power_supply_command_at = None
            snapshot = self.backend.dispatch(
                "powerSupply.read",
                {"stationId": "1", "value": value_name},
            )

        self.assertEqual(
            controller.commands,
            [
                [0xB4, 0x88, 0x00, 0x00],
                [0xB4, 0x8B, 0x00, 0x00],
                [0xB4, 0x8C, 0x00, 0x00],
                [0xB4, 0x8D, 0x00, 0x00],
            ],
        )
        power_supply = snapshot["devices"]["powerSupply"]
        self.assertAlmostEqual(power_supply["inputVoltageV"], 24.68)
        self.assertAlmostEqual(power_supply["outputVoltageV"], 12.34)
        self.assertAlmostEqual(power_supply["outputCurrentA"], 4.56)
        self.assertAlmostEqual(power_supply["temperatureC"], 37.25)

    def test_stale_second_station_requests_cannot_control_the_single_runtime(self) -> None:
        controller = _FakeController()
        self.backend.runtime.power_supply_controller = controller
        original = dict(self.backend.runtime.configuration)
        for method, params in (
            ("powerSupply.setCurrent", {"currentA": 3}),
            ("app.configure", {"sn": "WRONG-SN"}),
            ("automatic.start", {}),
            ("device.refresh", {"device": "powerSupply"}),
        ):
            with self.subTest(method=method), self.assertRaisesRegex(ValueError, "单工位"):
                self.backend.dispatch(method, {"stationId": "2", **params})
            with self.subTest(method=method), self.assertRaisesRegex(ValueError, "未知视图"):
                self.backend.dispatch(method, {"view": "automatic_2", **params})
        self.assertEqual(controller.writes, [])
        self.assertEqual(self.backend.runtime.configuration, original)
        with self.assertRaisesRegex(ValueError, "单工位"):
            self.backend.snapshot({"stationId": "2"})

    def test_snapshot_lists_all_ch341_ports_with_the_selected_port(self) -> None:
        locations = ["PCIROOT(0)#USB(1)", "PCIROOT(0)#USB(2)"]
        self.backend.runtime.power_supply_controller = _FakeController()
        self.backend.runtime.configuration["ch341SelectedLocationPath"] = locations[0]
        self.backend.ch341_descriptors = [Ch341DeviceDescriptor(i, f"iface-{i}", loc) for i, loc in enumerate(locations)]
        ports = self.backend.snapshot()["devices"]["powerSupply"]["ch341"]["ports"]
        self.assertEqual([(port["locationPath"], port["deviceIndex"]) for port in ports], list(zip(locations, (0, 1))))

    def test_spectrometer_open_updates_and_persists_identity(self) -> None:
        station = self.backend.runtime
        station.configuration["spectrometerDeviceId"] = 5
        station.configuration["spectrometerResource"] = "Ocean Insight | 设备 ID 5"
        self.backend.spectrometer_resources = [
            {"label": "Ocean Insight | 设备 ID 5", "deviceId": 5}
        ]

        station._on_spectrometer_device_opened(7)

        self.assertEqual(station.configuration["spectrometerDeviceId"], 7)
        self.assertEqual(
            station.configuration["spectrometerResource"],
            "Ocean Insight | 设备 ID 7",
        )
        self.assertEqual(
            self.backend.spectrometer_resources,
            [{"label": "Ocean Insight | 设备 ID 7", "deviceId": 7, "serialNumber": ""}],
        )
        self.backend._persist_configuration()
        persisted = self.backend.settings.get("runtime/configuration")
        self.assertEqual(persisted["spectrometerResource"], "Ocean Insight | 设备 ID 7")
        self.assertEqual(persisted["spectrometerDeviceId"], 7)
        self.assertIn("光谱仪设备 ID 已从 5 自动更新为 7", self.backend.status_message)
        self.assertFalse(
            any(notice["title"].endswith("光谱仪设备已重绑定") for notice in self.backend.notices)
        )

        notice_count = len(self.backend.notices)
        station._on_spectrometer_device_opened(7)
        self.assertEqual(len(self.backend.notices), notice_count)

    def test_power_meter_detection_selects_first_device_and_persists_it(self) -> None:
        option = PowerMeterOption(
            resource="OPHIR::USB::3103403",
            device_type="Ophir USB",
            detail="USB 表头 SN 3103403 | 探头 SN PROBE-001",
            driver_kind="ophir",
            serial_number="PROBE-001",
        )
        second_option = PowerMeterOption(
            resource="ASRL9::INSTR",
            device_type="LaserPoint",
            detail="探头 SN 654321",
            driver_kind="laserpoint",
            serial_number="654321",
        )
        instances = []

        class FakeDetectThread:
            detected = Signal(object)
            status = Signal(str)
            failed = Signal(str)
            finished = Signal()

            def __init__(self, preferred_resource: str = "") -> None:
                self.preferred_resource = preferred_resource
                instances.append(self)

            def start(self) -> None:
                return

        with patch("tauri_bridge.device_discovery.PowerMeterDetectThread", FakeDetectThread):
            self.backend.dispatch(
                "device.refresh",
                {"stationId": "1", "device": "powerMeter"},
            )

        instances[0].status.emit("正在检测串口 1/1：ASRL7::INSTR（依次尝试 彩煌、Coherent、LaserPoint）")
        scanning_snapshot = self.backend.snapshot({"stationId": "1"})
        self.assertTrue(scanning_snapshot["devices"]["powerMeter"]["detecting"])
        self.assertEqual(
            scanning_snapshot["devices"]["powerMeter"]["detail"],
            "正在检测串口 1/1：ASRL7::INSTR（依次尝试 彩煌、Coherent、LaserPoint）",
        )
        instances[0].detected.emit([option, second_option])
        instances[0].finished.emit()

        runtime = self.backend.runtime.configuration
        self.assertEqual(runtime["powerMeterResource"], option.resource)
        self.assertEqual(runtime["powerMeterDriverKind"], "ophir")
        self.assertEqual(runtime["powerMeterSerialNumber"], "PROBE-001")
        persisted = self.backend.settings.get("runtime/configuration")
        self.assertEqual(persisted["powerMeterResource"], option.resource)
        self.assertEqual(persisted["powerMeterDriverKind"], "ophir")
        self.assertEqual(persisted["powerMeterSerialNumber"], "PROBE-001")
        self.assertEqual(
            self.backend.snapshot({"stationId": "1"})["devices"]["powerMeter"]["resources"],
            [option.label(), second_option.label()],
        )
        self.assertEqual(
            self.backend.snapshot({"stationId": "1"})["devices"]["powerMeter"]["detail"],
            "识别完成：发现 2 台兼容功率计",
        )

    def test_selected_devices_remain_in_available_options(self) -> None:
        occupied_meter = PowerMeterOption(
            resource="ASRL3::INSTR",
            device_type="彩煌串口",
            detail="COM3",
            driver_kind="caihuang",
        )
        available_meter = PowerMeterOption(
            resource="OPHIR::USB::3103403",
            device_type="Ophir USB",
            detail="USB SN 3103403",
            driver_kind="ophir",
        )
        self.backend.power_meter_options = [occupied_meter, available_meter]
        self.backend.spectrometer_resources = [
            {"label": "Ocean Insight | 设备 ID 5", "deviceId": 5},
            {"label": "Ocean Insight | 设备 ID 7", "deviceId": 7},
        ]
        station_one = self.backend.runtime
        station_one.configuration["powerMeterResource"] = occupied_meter.resource
        station_one.configuration["spectrometerResource"] = "Ocean Insight | 设备 ID 5"
        station_one.configuration["spectrometerDeviceId"] = 5
        station_one.power_meter_reader = MagicMock(is_ready=True)
        station_one.spectrometer_reader = MagicMock(is_ready=True)

        station_one_devices = self.backend.snapshot({"stationId": "1"})["devices"]
        self.assertEqual(
            station_one_devices["powerMeter"]["resources"],
            [occupied_meter.label(), available_meter.label()],
        )
        self.assertEqual(
            station_one_devices["spectrometer"]["resources"],
            ["Ocean Insight | 设备 ID 5", "Ocean Insight | 设备 ID 7"],
        )

    def test_spectrometer_requires_an_explicit_runtime_selection(self) -> None:
        with self.assertRaisesRegex(ValueError, "请先选择光谱仪设备"):
            self.backend.runtime.start_spectrometer()

    def test_ch341_detection_completion_is_published_as_toast(self) -> None:
        instances = []

        class FakeDiscoveryThread:
            completed = Signal(object)
            status = Signal(str)
            failed = Signal(str)
            finished = Signal()

            def __init__(self, discover) -> None:
                self.discover = discover
                instances.append(self)

            def start(self) -> None:
                return

        with patch("tauri_bridge.device_discovery._DeviceDiscoveryThread", FakeDiscoveryThread):
            self.backend.dispatch(
                "device.refresh",
                {"device": "powerSupply"},
            )

        instances[0].completed.emit(("ch341", []))
        instances[0].finished.emit()

        notice = self.backend.notices[-1]
        self.assertEqual(notice["level"], "info")
        self.assertEqual(notice["title"], "CH341 识别")
        self.assertEqual(notice["message"], "识别完成：发现 0 个 CH341 设备")
        self.assertNotIn("stationId", notice)

        station = self.backend.runtime
        station.power_supply_kind = "tdk"
        station.configuration["powerSupplyKind"] = "tdk"
        tdk_snapshot = self.backend.snapshot()["devices"]["powerSupply"]
        self.assertFalse(tdk_snapshot["detecting"])
        self.assertEqual(tdk_snapshot["detail"], "未连接")

    def test_ch341_detection_selects_device_zero_automatically(self) -> None:
        instances = []

        class FakeDiscoveryThread:
            completed = Signal(object)
            status = Signal(str)
            failed = Signal(str)
            finished = Signal()

            def __init__(self, discover) -> None:
                self.discover = discover
                instances.append(self)

            def start(self) -> None:
                return None

        descriptors = [
            Ch341DeviceDescriptor(0, "iface-0", "PCIROOT(0)#USB(1)"),
            Ch341DeviceDescriptor(1, "iface-1", "PCIROOT(0)#USB(2)"),
        ]
        with patch("tauri_bridge.device_discovery._DeviceDiscoveryThread", FakeDiscoveryThread):
            self.backend.dispatch(
                "device.refresh",
                {"stationId": "1", "device": "powerSupply"},
            )

        instances[0].completed.emit(("ch341", descriptors))
        instances[0].finished.emit()

        self.assertEqual(
            self.backend.runtime.configuration["ch341SelectedLocationPath"],
            "PCIROOT(0)#USB(1)",
        )

    def test_spectrometer_detection_selects_first_device_automatically(self) -> None:
        instances = []

        class FakeDiscoveryThread:
            completed = Signal(object)
            status = Signal(str)
            failed = Signal(str)
            finished = Signal()

            def __init__(self, discover) -> None:
                self.discover = discover
                instances.append(self)

            def start(self) -> None:
                return None

        with patch("tauri_bridge.device_discovery._DeviceDiscoveryThread", FakeDiscoveryThread):
            self.backend.dispatch(
                "device.refresh",
                {"stationId": "1", "device": "spectrometer"},
            )

        instances[0].completed.emit(
            [
                {"deviceId": 11, "serialNumber": "OCEAN-A"},
                {"deviceId": 12, "serialNumber": "OCEAN-B"},
            ]
        )
        instances[0].finished.emit()

        config = self.backend.runtime.configuration
        self.assertEqual(config["spectrometerDeviceId"], 11)
        self.assertEqual(config["spectrometerSerialNumber"], "OCEAN-A")
        self.assertEqual(
            config["spectrometerResource"],
            "Ocean Insight | 设备 ID 11 | SN OCEAN-A",
        )
        self.assertEqual(len(self.backend.spectrometer_resources), 2)

    def test_ch341_connection_opens_selected_index_at_20_khz(self) -> None:
        location = "PCIROOT(0)#USB(2)"
        station = self.backend.runtime
        station.configuration.update(
            {
                "powerSupplyKind": "ch341",
                "ch341SelectedLocationPath": location,
            }
        )
        station.power_supply_kind = "ch341"
        self.backend.ch341_discovery_state = "ready"
        self.backend.ch341_descriptors = [
            Ch341DeviceDescriptor(1, "iface-1", location)
        ]
        controller = MagicMock()
        controller.connect_device.return_value = (True, {"device_index": 1})
        controller.get_device_interface_path.return_value = "iface-1"

        with patch(
            "tauri_bridge.station_runtime.create_ch341_controller",
            return_value=controller,
        ) as create_controller:
            with patch.object(self.backend, "scan_ch341", return_value=None):
                with patch(
                    "tauri_bridge.station_runtime.get_location_path_from_interface_path",
                    return_value=location,
                ):
                    station.connect_power_supply()

        create_controller.assert_called_once_with(device_index=1)
        controller.set_i2c_speed.assert_called_once_with(0)
        controller.connect_device.assert_called_once_with(1)
        self.assertIs(station.power_supply_controller, controller)
        self.assertEqual(station.connected_ch341_port["name"], "Device 1")

    def test_ch341_failed_open_is_not_reported_as_connected(self) -> None:
        location = "PCIROOT(0)#USB(1)"
        station = self.backend.runtime
        station.configuration["ch341SelectedLocationPath"] = location
        station.configuration["ch341PortBindings"] = [
            {"locationPath": location, "name": "1号工位"}
        ]
        station.power_supply_kind = "ch341"
        self.backend.ch341_discovery_state = "ready"
        self.backend.ch341_descriptors = [
            Ch341DeviceDescriptor(0, "iface-0", location)
        ]
        controller = MagicMock()
        controller.connect_device.return_value = (False, "无法打开设备")

        with patch(
            "tauri_bridge.station_runtime.create_ch341_controller",
            return_value=controller,
        ):
            with patch.object(self.backend, "scan_ch341", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "无法打开设备"):
                    station.connect_power_supply()

        self.assertIsNone(station.power_supply_controller)
        controller.get_device_interface_path.assert_not_called()

    def test_ch341_post_open_port_mismatch_disconnects_device(self) -> None:
        location = "PCIROOT(0)#USB(1)"
        station = self.backend.runtime
        station.configuration["ch341SelectedLocationPath"] = location
        station.configuration["ch341PortBindings"] = [
            {"locationPath": location, "name": "1号工位"}
        ]
        station.power_supply_kind = "ch341"
        self.backend.ch341_discovery_state = "ready"
        self.backend.ch341_descriptors = [
            Ch341DeviceDescriptor(0, "iface-0", location)
        ]
        controller = MagicMock()
        controller.connect_device.return_value = (True, "connected")
        controller.get_device_interface_path.return_value = "iface-other"
        controller.disconnect_device.return_value = True

        with patch(
            "tauri_bridge.station_runtime.create_ch341_controller",
            return_value=controller,
        ):
            with patch.object(self.backend, "scan_ch341", return_value=None):
                with patch(
                    "tauri_bridge.station_runtime.get_location_path_from_interface_path",
                    return_value="PCIROOT(0)#USB(2)",
                ):
                    with self.assertRaisesRegex(RuntimeError, "端口复核不一致"):
                        station.connect_power_supply()

        controller.disconnect_device.assert_called_once_with()
        self.assertIsNone(station.power_supply_controller)

    def test_emergency_stop_confirms_zero_current(self) -> None:
        controller = _FakeController()
        controller.current_a = 5.0
        self.backend.runtime.power_supply_controller = controller
        self.backend.runtime.active_current_a = 5.0
        self.backend.dispatch("app.stopAll", {})
        self.assertEqual(controller.current_a, 0.0)
        self.assertEqual(self.backend.runtime.active_current_a, 0.0)

    def test_emergency_stop_signals_before_cleanup_and_still_stops_pd_on_failure(self) -> None:
        events = []
        def fail_cleanup():
            events.append("cleanup")
            raise RuntimeError("power shutdown failed")
        with (
            patch.object(self.backend.runtime, "request_emergency_stop", side_effect=lambda _reason: events.append("signal")),
            patch.object(self.backend.runtime, "stop_all", side_effect=fail_cleanup),
            patch.object(self.backend, "_stop_pd", side_effect=lambda _runtime: events.append("pd")),
        ):
            with self.assertRaisesRegex(RuntimeError, "power shutdown failed"):
                self.backend._stop_all()
        self.assertEqual(events, ["signal", "cleanup", "pd"])

    def test_emergency_stop_signal_does_not_wait_for_station_state_lock(self) -> None:
        station = self.backend.runtime
        station._lock.acquire()
        try:
            worker = threading.Thread(
                target=station.request_emergency_stop,
                args=("急停",),
            )
            worker.start()
            worker.join(0.5)
            self.assertFalse(worker.is_alive())
            self.assertTrue(station._automatic_stop.is_set())
        finally:
            station._lock.release()
        ramp_thread = station._emergency_ramp_thread
        if ramp_thread is not None:
            ramp_thread.join(1.0)

    def test_safety_commands_do_not_depend_on_configuration_persistence(self) -> None:
        with patch.object(
            self.backend,
            "_persist_configuration",
            side_effect=RuntimeError("settings disk full"),
        ):
            snapshot = self.backend.dispatch("app.stopAll", {})

        self.assertTrue(snapshot["safety"]["shutdown"]["confirmed"])

    def test_manual_hardware_commands_are_rejected_while_automatic_owns_control(self) -> None:
        station = self.backend.runtime
        station.automatic.state = AutomaticTestState.PAUSED

        with self.assertRaisesRegex(RuntimeError, "硬件控制权由自动测试持有"):
            self.backend.dispatch("powerSupply.setCurrent", {"stationId": "1", "currentA": 1.0})

        snapshot = self.backend.snapshot({"view": "manual"})
        self.assertEqual(snapshot["safety"]["controlOwner"], "automatic")
        self.assertFalse(snapshot["safety"]["manualControlsAllowed"])

    def test_snapshot_reports_actual_saved_point_count(self) -> None:
        station = self.backend.runtime
        station.record_store.recorded_currents.update({2.0, 4.0})

        snapshot = self.backend.snapshot({"view": "automatic"})

        self.assertEqual(snapshot["automaticTest"]["savedPointCount"], 2)

    def test_operator_pause_publishes_reason_actions_and_deadline(self) -> None:
        station = self.backend.runtime
        station.automatic.settings = AutomaticTestSettings(
            pause_ramp_down_timeout_s=60.0,
            use_spectrometer=False,
        )
        station.automatic.state = AutomaticTestState.WAITING_STABLE

        station.pause_automatic()
        snapshot = self.backend.snapshot({"view": "automatic"})["automaticTest"]

        self.assertEqual(snapshot["pauseKind"], "operator")
        self.assertEqual(snapshot["pauseActions"], ["resume", "safe_end"])
        self.assertIsNotNone(snapshot["pauseStartedAtUtc"])
        self.assertIsNotNone(snapshot["pauseDeadlineAtUtc"])
        station.resume_automatic("resume")
        self.assertEqual(station.automatic.state, AutomaticTestState.WAITING_STABLE)

    def test_spectrum_pause_only_accepts_controlled_recovery_action(self) -> None:
        station = self.backend.runtime
        station.automatic.settings = AutomaticTestSettings(use_spectrometer=True)
        station.automatic.state = AutomaticTestState.WAITING_STABLE
        station.spectrometer_reader = MagicMock()
        station._set_automatic_pause(
            "光谱饱和",
            kind="spectrum_saturated",
            hold_current=True,
            retry_point=True,
        )

        with self.assertRaisesRegex(ValueError, "不允许"):
            station.resume_automatic("resume")

        station.resume_automatic("adjust_spectrum", {"integrationTimeUs": 12_000})
        self.assertEqual(station.configuration["integrationTimeUs"], 12_000)
        station.spectrometer_reader.use_fixed_integration_time.assert_called_once_with(12_000)

    def test_next_device_preserves_setup_and_clears_session_state(self) -> None:
        station = self.backend.runtime
        station.configuration.update(
            {
                "sn": "SN-DONE",
                "productModel": "PUMP-976",
                "batch": "B-23",
                "selectedScriptId": "standard",
            }
        )
        station.automatic.state = AutomaticTestState.COMPLETED
        station.shutdown_confirmed = True
        station.stable_power_points[2.0] = 5.0
        station.record_store.recorded_currents.add(2.0)
        station.automatic_started_at = 100.0
        station.automatic_finished_at = 200.0
        station.automatic_run_context = {"sn": "SN-DONE"}

        snapshot = self.backend.dispatch("automatic.nextDevice", {"stationId": "1"})

        self.assertEqual(snapshot["configuration"]["sn"], "")
        self.assertEqual(snapshot["configuration"]["productModel"], "PUMP-976")
        self.assertEqual(snapshot["configuration"]["batch"], "B-23")
        self.assertEqual(snapshot["automaticTest"]["state"], "idle")
        self.assertEqual(snapshot["automaticTest"]["savedPointCount"], 0)
        self.assertEqual(snapshot["measurements"]["stable"], [])
        self.assertIsNone(snapshot["automaticTest"]["elapsedS"])
        self.assertIsNone(snapshot["automaticTest"]["runContext"])
        self.assertIsNone(station.automatic_finished_at)

    def test_completed_test_can_restart_without_using_next_device(self) -> None:
        station = self.backend.runtime
        previous_store = station.record_store
        station.configuration.update(
            {
                "sn": "SN-RETEST",
                "powerMeterResource": "ASRL3::INSTR",
            }
        )
        station.power_supply_controller = _FakeController()
        station.power_meter_reader = MagicMock(is_ready=True)
        station.automatic.state = AutomaticTestState.COMPLETED
        station.shutdown_confirmed = False

        self.assertTrue(station.automatic_readiness()["ready"])

        with patch("tauri_bridge.station_automatic.threading.Thread") as thread_class:
            station.start_automatic({})

        self.assertEqual(station.configuration["sn"], "SN-RETEST")
        self.assertIsNot(station.record_store, previous_store)
        self.assertEqual(station.automatic.state, AutomaticTestState.STARTING)
        self.assertEqual(station.automatic_run_context["sn"], "SN-RETEST")
        self.assertIsNone(station.automatic_finished_at)
        thread_class.return_value.start.assert_called_once_with()

    def test_manual_output_off_unlocks_completed_test(self) -> None:
        station = self.backend.runtime
        controller = _FakeController()
        controller.current_a = 0.0
        station.power_supply_kind = "tdk"
        station.power_supply_controller = controller
        station.automatic.state = AutomaticTestState.COMPLETED
        station.shutdown_confirmed = False

        snapshot = self.backend.dispatch(
            "powerSupply.setOutput",
            {"stationId": "1", "enabled": False},
        )

        self.assertTrue(snapshot["safety"]["shutdown"]["confirmed"])
        self.assertTrue(snapshot["automaticTest"]["canNextDevice"])
        self.assertNotIn(
            "automatic_not_idle",
            {item["code"] for item in snapshot["automaticTest"]["readiness"]["blockers"]},
        )

    def test_manual_output_on_relocks_completed_test(self) -> None:
        station = self.backend.runtime
        controller = _FakeController()
        controller.output_enabled = False
        station.power_supply_kind = "tdk"
        station.power_supply_controller = controller
        station.automatic.state = AutomaticTestState.COMPLETED
        station.shutdown_confirmed = True

        snapshot = self.backend.dispatch(
            "powerSupply.setOutput",
            {"stationId": "1", "enabled": True},
        )

        self.assertFalse(snapshot["safety"]["shutdown"]["confirmed"])
        self.assertFalse(snapshot["automaticTest"]["canNextDevice"])

    def test_safe_disconnect_unlocks_completed_test(self) -> None:
        station = self.backend.runtime
        controller = _FakeController()
        controller.output_enabled = False
        controller.current_a = 0.0
        station.power_supply_kind = "tdk"
        station.power_supply_controller = controller
        station.automatic.state = AutomaticTestState.COMPLETED
        station.shutdown_confirmed = False

        snapshot = self.backend.dispatch(
            "powerSupply.disconnect",
            {"stationId": "1"},
        )

        self.assertTrue(snapshot["safety"]["shutdown"]["confirmed"])
        blocker_codes = {
            item["code"] for item in snapshot["automaticTest"]["readiness"]["blockers"]
        }
        self.assertNotIn("automatic_not_idle", blocker_codes)
        self.assertIn("power_supply_not_connected", blocker_codes)

    def test_automatic_export_is_queued_without_waiting_for_excel(self) -> None:
        station = self.backend.runtime
        station.record_store.begin_session(
            Path(self.temp_dir.name) / "excel",
            "SN-ASYNC",
            datetime.now(),
            test_station="工位 1",
            mode="automatic",
        )
        record = ExcelTestRecord(
            current_a=2.0,
            voltage_v=8.0,
            power_w=5.0,
            efficiency=0.3,
            peak_wavelength_nm=976.0,
            centroid_nm=976.0,
            fwhm_nm=0.4,
            pib=0.95,
            wavelength=[975.0, 976.0],
            intensity=[10.0, 20.0],
            test_station="工位 1",
        )
        station.record_store.queue(record)
        captured: list[ExportTask] = []

        with patch.object(
            self.backend.export_worker,
            "submit",
            side_effect=lambda task: captured.append(task) or True,
        ):
            station._queue_automatic_export()

        self.assertEqual(station.export_status, "exporting")
        self.assertEqual(len(captured), 1)
        captured[0].callback(str(captured[0].target_path), None)  # type: ignore[misc]
        self.assertEqual(station.export_status, "completed")
        self.assertEqual(station.record_store.exported_currents, {2.0})

    def test_snapshot_views_use_single_measurements_and_reject_removed_views(self) -> None:
        self.backend.runtime.latest_spectrum = SimpleNamespace(
            wavelength=[975.0, 976.0], intensity=[100.0, 500.0], saturation=None,
            stats=None, smsr=None, peak_annotations=(),
        )
        for view in ("automatic", "manual", "automatic_1", "manual_1"):
            snapshot = self.backend.snapshot({"view": view})
            self.assertEqual(snapshot["measurements"]["spectrum"]["wavelengthNm"], [975.0, 976.0])
            self.assertNotIn("stations", snapshot)
        for view in ("automatic_2", "manual_2", "pd_2"):
            with self.subTest(view=view), self.assertRaisesRegex(ValueError, "未知视图"):
                self.backend.snapshot({"view": view})

    def test_pd_history_is_only_included_in_the_pd_view(self) -> None:
        points = [{"elapsedS": 1.0, "value": 2.0}]
        self.backend.runtime.pd_state["points"] = points
        self.backend.runtime.series_revisions["pd"] = 1
        self.assertEqual(self.backend.snapshot({"view": "pd"})["pd"]["points"], points)
        self.assertEqual(self.backend.snapshot({"view": "pd_1"})["pd"]["points"], points)
        self.assertNotIn("points", self.backend.snapshot({"view": "automatic"})["pd"])

    def test_snapshot_is_safe_while_power_samples_arrive(self) -> None:
        station = self.backend.runtime
        errors: list[Exception] = []
        start = threading.Barrier(2)

        def publish_samples() -> None:
            try:
                start.wait()
                for index in range(1_000):
                    station._on_power_reading(
                        PowerMeterReading(
                            elapsed_s=index / 100.0,
                            power_w=0.1 + index / 1_000_000.0,
                            stable=False,
                            stable_span_w=0.0,
                            stable_window_s=3.0,
                            stable_median_w=0.1,
                            stability_generation=0,
                        )
                    )
            except Exception as exc:
                errors.append(exc)

        def collect_snapshots() -> None:
            try:
                start.wait()
                for _ in range(300):
                    snapshot = self.backend.snapshot({"view": "automatic"})
                    self.assertIn("measurements", snapshot)
            except Exception as exc:
                errors.append(exc)

        publisher = threading.Thread(target=publish_samples)
        collector = threading.Thread(target=collect_snapshots)
        publisher.start()
        collector.start()
        publisher.join()
        collector.join()
        self.assertEqual(errors, [])

    def test_export_queue_processes_tasks_sequentially(self) -> None:
        worker = ExportQueueWorker()
        worker.start()
        out_dir = Path(self.temp_dir.name)
        records = [
            ExcelTestRecord(
                current_a=1.0,
                voltage_v=1.5,
                power_w=0.8,
                efficiency=53.3,
                peak_wavelength_nm=976.0,
                centroid_nm=976.0,
                fwhm_nm=0.5,
                pib=95.0,
                wavelength=[975.0, 976.0, 977.0],
                intensity=[10.0, 100.0, 10.0],
                smsr_db=35.0,
                test_station="工位 1",
            )
        ]
        results: list[str] = []
        path1 = out_dir / "st1.xlsx"
        path2 = out_dir / "st2.xlsx"

        task1 = ExportTask(path1, records, lambda p, e: results.append(str(p)))
        task2 = ExportTask(path2, records, lambda p, e: results.append(str(p)))

        self.assertTrue(worker.submit(task1))
        self.assertTrue(worker.submit(task2))

        self.assertTrue(worker.graceful_stop(timeout_s=5.0))
        self.assertEqual(len(results), 2)
        self.assertTrue(path1.exists())
        self.assertTrue(path2.exists())
        self.assertFalse(worker.submit(task1))

    def test_export_queue_reports_timeout_without_dropping_accepted_task(self) -> None:
        worker = ExportQueueWorker()
        started = threading.Event()
        release = threading.Event()
        callback_results: list[tuple[str | None, Exception | None]] = []
        task = ExportTask(
            Path(self.temp_dir.name) / "slow.xlsx",
            [],
            lambda path, error: callback_results.append((path, error)),
        )

        def slow_save(*_args: object, **_kwargs: object) -> Path:
            started.set()
            release.wait(2.0)
            return task.target_path

        with patch("tauri_bridge.export_queue.save_test_records", side_effect=slow_save):
            worker.start()
            self.assertTrue(worker.submit(task))
            self.assertTrue(started.wait(1.0))
            self.assertFalse(worker.graceful_stop(timeout_s=0.01))
            self.assertFalse(worker.submit(task))
            release.set()
            self.assertTrue(worker.graceful_stop(timeout_s=1.0))

        self.assertEqual(callback_results, [(str(task.target_path), None)])


if __name__ == "__main__":
    unittest.main()
