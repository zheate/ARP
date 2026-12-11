"""Hardware-free regressions for CH341 timing without blocking live snapshots."""

import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from combined_test.automation import AutomaticTestSettings, AutomaticTestState, MIN_POWER_SUPPLY_COMMAND_INTERVAL_S
from combined_test.models import PowerMeterReading
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tests.test_station_runtime import _FakeController


class Ch341CommandWaitTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.backend = HeadlessBackend(JsonSettings(Path(directory.name) / "settings.json"))
        self.addCleanup(self.backend.export_worker.graceful_stop, 2)
        self.station = self.backend.runtime
        self.controller = _FakeController()
        self.station.power_supply_controller = self.controller
        self.station.power_supply_kind = "ch341"
        self.station.configuration["powerSupplyKind"] = "ch341"
        self.station.automatic.set_state(AutomaticTestState.SETTING_CURRENT)

    def test_output_start_does_not_block_live_samples_and_snapshots(self):
        self.station.automatic.set_state(AutomaticTestState.IDLE)
        self.station._last_power_supply_command_at = time.monotonic()
        waiting = threading.Event()
        wait = self.station._wait_power_supply_command_interval

        def observe_wait(seconds):
            waiting.set()
            wait(seconds)

        def sample():
            self.station._on_power_reading(PowerMeterReading(1.0, 3.5, False, 0.1, 0.2, 3.5))
            return self.backend.snapshot({"view": "manual"})

        with patch.object(self.station, "_wait_power_supply_command_interval", observe_wait), ThreadPoolExecutor(2) as pool:
            start = pool.submit(self.backend.dispatch, "powerSupply.setOutput", {"enabled": True})
            self.assertTrue(waiting.wait(1))
            snapshot = pool.submit(sample).result(timeout=0.3)
            self.assertEqual(snapshot["devices"]["powerMeter"]["powerW"], 3.5)
            self.assertIsNone(snapshot["devices"]["powerSupply"]["outputEnabled"])
            self.assertTrue(start.result(timeout=5)["devices"]["powerSupply"]["outputEnabled"])

    def test_lpower_manual_sequence_for_both_power_on_defaults(self):
        station = self.station
        station.automatic.set_state(AutomaticTestState.IDLE)
        for initial_current in (1.0, 0.0):
            with self.subTest(initial_current=initial_current):
                operations = []
                class Bus:
                    current = initial_current

                    def i2c_write(self, address, payload):
                        operations.append((address, tuple(payload)))
                        if payload == [0xB4, 1, 0, 0]:
                            self.current = 0
                        if payload[1] == 0xFF:
                            self.current = payload[2] + payload[3] / 100
                        return True, "ok"

                    def i2c_write_read(self, address, payload, size):
                        operations.append((address, tuple(payload)))
                        return True, [0x5A, 0x28, int(self.current), 0]

                station.power_supply_controller = Bus()
                self.assertIsNone(self.backend.snapshot()["devices"]["powerSupply"]["outputEnabled"])
                with patch("tauri_bridge.station_runtime.MIN_POWER_SUPPLY_COMMAND_INTERVAL_S", 0):
                    with self.assertRaisesRegex(ValueError, "先开启"):
                        station.set_current({"currentA": 1.0})
                    station.configuration["setCurrentA"] = 4.5
                    station.latest_power_supply_output_current_a = 0.0
                    station.set_output({"enabled": True})
                    self.assertEqual(operations, [(0x41, (0xB4, 1, 0x80, 0))])
                    self.assertEqual(station.configuration["setCurrentA"], 4.5)
                    self.assertIsNone(station.latest_power_supply_output_current_a)
                    self.assertIsNone(station.active_current_a)
                    self.assertTrue(station._power_supply().output_enabled)
                    station.set_output({"enabled": False})
                self.assertFalse(station._power_supply().output_enabled)
                self.assertTrue(station.shutdown_confirmed)
                self.assertEqual(operations, [(0x41, (0xB4, cmd, value, 0)) for cmd, value in (
                    (0x01, 0x80), (0x01, 0), (0x8C, 0),
                )])

    def test_invalid_feedback_never_confirms_shutdown_or_allows_enable(self):
        from unittest.mock import Mock
        bus = Mock(spec=["i2c_write", "i2c_write_read"])
        bus.i2c_write.return_value = (True, "")
        self.station.power_supply_controller = bus
        with patch("tauri_bridge.station_runtime.MIN_POWER_SUPPLY_COMMAND_INTERVAL_S", 0):
            for frame in ([0x5A, 0x4D, 0, 0], [0xFF] * 4):
                bus.reset_mock()
                bus.i2c_write_read.return_value = (True, frame)
                self.station.latest_power_supply_output_current_a = 0.07
                self.station.latest_power_supply_output_voltage_v = 19.94
                with self.assertRaisesRegex(RuntimeError, "回读帧无效"):
                    self.station.set_output({"enabled": False})
                self.assertFalse(self.station.shutdown_confirmed)
                status = self.backend.snapshot()["devices"]["powerSupply"]
                self.assertIsNone(status["outputEnabled"])
                self.assertIsNone(status["outputCurrentA"])
                self.assertIsNone(status["outputVoltageV"])
                with self.assertRaisesRegex(Exception, "下电尚未确认"):
                    self.station.set_output({"enabled": True})
                bus.i2c_write.assert_called_once_with(0x41, [0xB4, 1, 0, 0])
                bus.i2c_write_read.assert_called_once()
            bus.i2c_write_read.return_value = (True, [0x5A, 0x28, 0, 0])
            self.station.set_output({"enabled": False})
            self.assertTrue(self.station.shutdown_confirmed)

    def test_automatic_and_aging_enable_before_points_and_disable_at_end(self):
        station = self.station
        for script, method in (("standard", "_run_automatic_point"), ("aging", "_run_aging_cycle")):
            with self.subTest(script=script):
                self.controller.output_enabled = False
                station.configuration["selectedScriptId"] = script
                station.automatic.settings = AutomaticTestSettings()
                station.automatic.currents = (2.0,)
                station._automatic_command_generation = station.command_safety.token()
                station.active_current_a = 1.0
                self.assertNotIn("output_current_not_zero", [item["code"] for item in station.automatic_readiness()["blockers"]])
                self.controller.writes.clear()

                def first_point(*args):
                    self.assertTrue(self.controller.output_enabled)
                    self.assertEqual(self.controller.writes, [])
                    read_current.assert_not_called()
                    station._set_automatic_current(station.automatic.currents[0])

                with patch.object(self.controller, "read_output_current", wraps=self.controller.read_output_current) as read_current, \
                     patch.object(station, method, side_effect=first_point) as point, \
                     patch.object(station, "record_store"), patch.object(station, "_queue_automatic_export"), \
                     patch("tauri_bridge.station_runtime.MIN_POWER_SUPPLY_COMMAND_INTERVAL_S", 0):
                    station._run_automatic()
                point.assert_called_once()
                self.assertEqual(self.controller.writes[0], 2.0)
                self.assertEqual(station.automatic_terminal_outcome, "succeeded")
                self.assertFalse(self.controller.output_enabled)
                self.assertTrue(station.shutdown_confirmed)

    def test_live_reading_and_snapshot_continue_during_automatic_current_wait(self):
        waiting = threading.Event()
        original_wait = self.station._automatic_stop.wait

        def observe_wait(seconds):
            waiting.set()
            return original_wait(seconds)

        # The previous point's voltage read just consumed a command slot.
        previous = time.monotonic()
        self.station._last_power_supply_command_at = previous
        write_times = []
        write = self.controller.set_output_current

        def timed_write(value):
            write_times.append(time.monotonic())
            write(value)

        def publish_and_snapshot():
            self.station._on_power_reading(PowerMeterReading(1.0, 3.5, False, 0.1, 0.2, 3.5))
            return self.backend.snapshot({"view": "automatic"})

        with patch.object(self.station._automatic_stop, "wait", observe_wait), \
             patch.object(self.controller, "set_output_current", timed_write), \
             ThreadPoolExecutor(max_workers=2) as pool:
            current = pool.submit(self.station._set_automatic_current, 4.0)
            self.assertTrue(waiting.wait(1))
            snapshot = pool.submit(publish_and_snapshot).result(timeout=0.3)
            self.assertEqual(snapshot["devices"]["powerMeter"]["powerW"], 3.5)
            self.assertEqual(snapshot["measurements"]["power"][-1]["powerW"], 3.5)
            self.assertEqual(self.controller.writes, [], "live updates must finish before current is written")
            current.result(timeout=2)
        self.assertGreaterEqual(write_times[0] - previous, MIN_POWER_SUPPLY_COMMAND_INTERVAL_S)
        self.assertEqual(self.controller.writes, [4.0])

    def test_concurrent_waiters_recheck_the_interval_before_each_write(self):
        previous = time.monotonic()
        self.station._last_power_supply_command_at = previous
        write_times = []
        write = self.controller.set_output_current

        def timed_write(value):
            write_times.append(time.monotonic())
            write(value)

        with patch.object(self.controller, "set_output_current", timed_write), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.station.set_current, {"currentA": 2.0}, wait_for_slot=True)
            second = pool.submit(self.station.set_current, {"currentA": 4.0}, wait_for_slot=True)
            first.result(timeout=4)
            second.result(timeout=4)
        self.assertCountEqual(self.controller.writes, [2.0, 4.0])
        for earlier, later in zip([previous, *write_times], write_times):
            # Command slots are timestamped immediately before driver dispatch.
            self.assertGreaterEqual(later - earlier, MIN_POWER_SUPPLY_COMMAND_INTERVAL_S - 0.005)

    def test_emergency_stop_cancels_the_waiting_current(self):
        waiting = threading.Event()
        original_wait = self.station._automatic_stop.wait

        def observe_wait(seconds):
            waiting.set()
            return original_wait(seconds)

        self.station._last_power_supply_command_at = time.monotonic()
        with patch.object(self.station._automatic_stop, "wait", observe_wait), ThreadPoolExecutor(max_workers=1) as pool:
            current = pool.submit(self.station._set_automatic_current, 4.0)
            self.assertTrue(waiting.wait(1))
            self.station.request_emergency_stop()
            try:
                with self.assertRaisesRegex(RuntimeError, "停止|失效"):
                    current.result(timeout=0.3)
            finally:
                self.station._emergency_ramp_thread.join(3)
        self.assertFalse(self.station._emergency_ramp_thread.is_alive())
        self.assertNotIn(4.0, self.controller.writes)
        self.assertEqual(self.controller.current_a, 0.0)

    def test_manual_command_still_rejects_an_occupied_slot(self):
        self.station.automatic.set_state(AutomaticTestState.IDLE)
        self.station._last_power_supply_command_at = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "电源命令过快"):
            self.station.set_current({"currentA": 4.0})
        self.assertEqual(self.controller.writes, [])

    def test_disconnect_during_wait_does_not_send_to_old_or_replacement_controller(self):
        waiting = threading.Event()
        original_wait = self.station._automatic_stop.wait

        def observe_wait(seconds):
            waiting.set()
            return original_wait(seconds)

        self.station._last_power_supply_command_at = time.monotonic()
        replacement = _FakeController()
        with patch.object(self.station._automatic_stop, "wait", observe_wait), ThreadPoolExecutor(max_workers=2) as pool:
            current = pool.submit(self.station.set_current, {"currentA": 4.0}, wait_for_slot=True)
            self.assertTrue(waiting.wait(1))
            pool.submit(self.station.disconnect_power_supply).result(timeout=4)
            with self.station._lock:
                self.station.power_supply_controller = replacement
            with self.assertRaisesRegex(RuntimeError, "失效"):
                current.result(timeout=2)
        self.assertFalse(self.controller.is_connected)
        self.assertEqual(self.controller.writes, [])
        self.assertEqual(replacement.writes, [])

    def test_next_point_waits_for_actual_journal_fsync(self):
        station = self.station
        station._automatic_command_generation = station.command_safety.token()
        settings = AutomaticTestSettings(use_spectrometer=False)
        station.automatic.settings = settings
        station.automatic.currents = (2.0, 4.0)
        station.automatic.dwell_times_s = (0.0, 0.0)
        station.record_store.begin_session(self.backend.settings.path.parent / "excel", "WAIT-FSYNC", datetime.now())
        station.record_store.configure_sequence(station.automatic.currents)
        reading = PowerMeterReading(1.0, 3.5, True, 0.1, 5.0, 3.5)
        entered, release, first_saved = threading.Event(), threading.Event(), threading.Event()
        original_fsync = os.fsync

        def delayed_fsync(fd):
            if not first_saved.is_set():
                entered.set()
                if not release.wait(2):
                    raise RuntimeError("test did not release fsync")
            original_fsync(fd)
            first_saved.set()

        def set_current(current):
            if current == 4.0:
                self.assertTrue(first_saved.is_set(), "next point preceded durable save")
            self.controller.set_output_current(current)
            station.active_current_a = current

        with patch.object(station, "_wait_for_automatic_acquisition"), \
             patch.object(station, "_wait_for_automatic_stability", return_value=(reading, None, 0, 0)), \
             patch.object(station, "_wait_for_automatic_stable_hold", return_value=(reading, None)), \
             patch.object(station, "_set_automatic_current", side_effect=set_current), \
             patch.object(station, "_reserve_power_supply_command"), \
             patch.object(station, "safe_ramp_down"), \
             patch.object(station, "_queue_automatic_export"), \
             patch("combined_test.session_journal.os.fsync", side_effect=delayed_fsync), \
             ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(station._run_automatic)
            try:
                self.assertTrue(entered.wait(1))
                self.assertEqual(self.controller.writes, [2.0])
                self.assertEqual(station.record_store.recorded_currents, set())
            finally:
                release.set()
            run.result(timeout=3)
        self.assertEqual(self.controller.writes, [2.0, 4.0])
        self.assertEqual(station.automatic_terminal_outcome, "succeeded")
        events = [json.loads(line) for line in station.record_store.journal_path.read_text().splitlines()]
        self.assertEqual([event["record"]["current_a"] for event in events if event["type"] == "point_committed"], [2.0, 4.0])
