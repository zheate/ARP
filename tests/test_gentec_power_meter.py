from __future__ import annotations

import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pyvisa import constants
from pyvisa.errors import VisaIOError

from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings
from tools import power_meter_mvp


RESOURCE = "ASRL7::INSTR"
STATUS = (
    ":0001A4C58", ":0001B3150", ":0001C2D32", ":0001D5333",
    ":0 001E 48 2D", ":0 001F 2D 32", ":0 0020 30 44", ":0 0021 00 00",
    ":0 002A 39 31", ":0 002B 36 39", ":0 002C 32 37", ":0 002D 00 00",
    ":1 0000 00 00",
)


class GentecVisaInstrument:
    def __init__(self, monitor: str = "Maestro") -> None:
        self.wavelength_nm = 1064
        self.closed = False
        self.accept_wavelength = True
        self.empty_wavelength_reply = False
        self.autoscale = True
        self.zero_enabled = False
        self.commands: list[str] = []
        self.sent_at: list[float] = []
        self.pending: deque[str] = deque()
        self.replies = {
            "*VER": (f"{monitor} Version 1.04.26",),
            "*STS": STATUS,
            "*GMD": ("Mode: 0",),
            "*CVU": ("+1.234567e+00",),
        }

    def flush(self, _mask: constants.BufferOperation) -> None:
        self.pending.clear()

    def write(self, command: str) -> None:
        if any(self.pending) or self.write_termination or "\r" in command or "\n" in command:
            raise AssertionError(f"Invalid serial framing for {command}")
        self.commands.append(command)
        self.sent_at.append(time.monotonic())
        if command.startswith("*PWC"):
            if self.accept_wavelength:
                self.wavelength_nm = int(command[4:])
            if self.empty_wavelength_reply:
                self.pending.append("")
        elif command == "*GWL":
            self.pending.append(f"PWC: {self.wavelength_nm}")
        elif command == "*GZO":
            self.pending.append(f"Zero: {int(self.zero_enabled)}")
        elif command == "*SOU":
            self.zero_enabled = True
            if self.autoscale:
                self.pending.extend(("Please Wait...", "Done!"))
        elif command == "*COU":
            self.zero_enabled = False
        else:
            self.pending.extend(self.replies[command])

    def read(self) -> str:
        if not self.pending:
            raise VisaIOError(constants.StatusCode.error_timeout)
        return self.pending.popleft()

    def close(self) -> None:
        self.closed = True


class GentecVisaManager:
    def __init__(self, instrument: GentecVisaInstrument) -> None:
        self.instrument = instrument

    def list_resources(self, _query: str) -> tuple[str, ...]:
        return (RESOURCE,)

    def open_resource(self, resource: str) -> GentecVisaInstrument:
        if resource != RESOURCE:
            raise VisaIOError(constants.StatusCode.error_resource_not_found)
        self.instrument.closed = False
        return self.instrument


@contextmanager
def simulated_visa(instrument: GentecVisaInstrument):
    manager = GentecVisaManager(instrument)
    with (
        patch.object(power_meter_mvp, "acquire_visa_resource_manager", return_value=manager),
        patch.object(power_meter_mvp, "release_visa_resource_manager") as release,
    ):
        yield manager, release


class GentecPowerMeterTests(unittest.TestCase):
    def test_probe_reads_documented_status_for_all_three_monitors(self) -> None:
        for monitor in ("Maestro", "U-Link", "INTEGRA"):
            with self.subTest(monitor=monitor):
                inst = GentecVisaInstrument(monitor)
                with simulated_visa(inst) as (manager, release):
                    result = power_meter_mvp.GentecPowerMeter.probe("COM7")
                    release.assert_called_once_with(manager)
                self.assertEqual(result.driver_kind, "gentec")
                self.assertEqual(result.serial_number, "199672")
                self.assertEqual(result.device_type, f"Gentec-EO {monitor.upper()}")
                self.assertEqual(result.detail, "XLP12-3S-H2-D0 | 探头 SN 199672")
                self.assertEqual(inst.commands, ["*VER", "*STS"])
                self.assertGreaterEqual(inst.sent_at[1] - inst.sent_at[0], 0.1)
                self.assertEqual((inst.baud_rate, inst.data_bits), (115200, 8))
                self.assertEqual((inst.write_termination, inst.read_termination), ("", "\r\n"))
                self.assertTrue(inst.closed)

    def test_probe_rejects_unknown_monitor_missing_serial_and_unterminated_status(self) -> None:
        for monitor, status in (
            ("Unrelated", STATUS),
            ("Maestro", (*STATUS[:8], STATUS[-1])),
            ("Maestro", STATUS[:-1]),
        ):
            with self.subTest(monitor=monitor, status_length=len(status)):
                inst = GentecVisaInstrument(monitor)
                inst.replies["*STS"] = status
                with simulated_visa(inst):
                    self.assertIsNone(power_meter_mvp.GentecPowerMeter.probe(RESOURCE))
                self.assertTrue(inst.closed)
                if monitor == "Unrelated":
                    self.assertEqual(inst.commands, ["*VER"])

    def test_wavelength_requires_watts_and_exact_readback(self) -> None:
        inst = GentecVisaInstrument()
        with simulated_visa(inst), closing(power_meter_mvp.GentecPowerMeter(RESOURCE)) as meter:
            with self.assertRaisesRegex(ValueError, "整数"):
                meter.set_wavelength(976.5)
            self.assertEqual(inst.commands, [])
            inst.replies["*GMD"] = ("Mode: 6",)
            with self.assertRaisesRegex(RuntimeError, "瓦特"):
                meter.set_wavelength(976)
            self.assertEqual(inst.commands, ["*GMD"])
            inst.replies["*GMD"] = ("Mode: 0",)
            inst.accept_wavelength = False
            with self.assertRaisesRegex(RuntimeError, "PWC: 1064"):
                meter.set_wavelength(976)
            self.assertEqual(inst.commands[-3:], ["*GMD", "*PWC00976", "*GWL"])
            inst.accept_wavelength = True
            inst.empty_wavelength_reply = True
            meter.set_wavelength(976)
            self.assertEqual(inst.wavelength_nm, 976)

    def test_reading_rejects_invalid_and_over_range_values(self) -> None:
        inst = GentecVisaInstrument()
        with simulated_visa(inst), closing(power_meter_mvp.GentecPowerMeter(RESOURCE)) as meter:
            inst.replies["*CVU"] = ("-1.225631 e-02",)
            self.assertEqual(meter.read_power_w(), -0.01225631)
            for reply in ("3.40282e+038", "1e999", "OUT OF RANGE", "NaN", "4 dBm"):
                with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                    inst.replies["*CVU"] = (reply,)
                    meter.read_power_w()

    def test_zero_confirms_fixed_and_autoscale_results(self) -> None:
        inst = GentecVisaInstrument()
        with simulated_visa(inst), closing(power_meter_mvp.GentecPowerMeter(RESOURCE)) as meter:
            for autoscale in (False, True):
                inst.autoscale = autoscale
                meter.set_relative_zero(True)
                self.assertTrue(inst.zero_enabled)
                meter.set_relative_zero(False)
                self.assertFalse(inst.zero_enabled)


class GentecStationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output_dir = Path(temp.name)
        self.settings = JsonSettings(self.output_dir / "settings.json")
        self.backend = HeadlessBackend(self.settings)
        self.addCleanup(self.backend.export_worker.graceful_stop, timeout_s=5.0)

    def _discover(self, manager: GentecVisaManager) -> None:
        @contextmanager
        def list_mock_serial_ports():
            yield manager

        with (
            patch("combined_test.devices.visa_resource_manager", list_mock_serial_ports),
            patch.object(power_meter_mvp.CaihuangPowerMeter, "probe", return_value=None),
            patch.object(power_meter_mvp.CoherentPowerMeter, "probe", return_value=None),
            patch.object(power_meter_mvp.LaserPointPowerMeter, "probe", return_value=None),
            patch.object(power_meter_mvp.OphirPowerMeter, "probe_all", return_value=[]),
        ):
            self.backend.dispatch("device.refresh", {"device": "powerMeter"})
            worker = self.backend.power_meter_detect_thread
            if worker is not None:
                self.assertTrue(worker.wait(3000))
            self.assertEqual(len(self.backend.power_meter_options), 1, self.backend.power_meter_detection_detail)

    def _expect_reading(self, method: str, params: dict) -> None:
        station = self.backend.runtime
        received = threading.Event()
        accept_reading = station._on_power_reading

        def capture_reading(reading):
            accept_reading(reading)
            received.set()

        with patch.object(station, "_on_power_reading", side_effect=capture_reading):
            try:
                self.backend.dispatch(method, params)
                self.assertTrue(received.wait(3.0), station.power_meter_error)
                self.assertEqual(station.latest_power.power_w, 1.234567)
            finally:
                station.stop_power_meter()

    def test_refresh_persists_identity_and_manual_and_automatic_starts_read_watts(self) -> None:
        inst = GentecVisaInstrument("U-Link")
        station = self.backend.runtime
        with simulated_visa(inst) as (manager, _release):
            self._discover(manager)
            expected = {
                "powerMeterResource": RESOURCE,
                "powerMeterSerialNumber": "199672",
                "powerMeterDriverKind": "gentec",
            }
            saved = self.settings.get("runtime/configuration")
            self.assertEqual({key: saved[key] for key in expected}, expected)
            self.assertIn("Gentec-EO U-LINK", self.backend.snapshot()["devices"]["powerMeter"]["resources"][0])
            self._expect_reading("powerMeter.start", {})
            self.backend.dispatch("powerMeter.setRelativeZero", {"enabled": True})
            self.assertTrue(inst.zero_enabled)
            self.backend.dispatch("powerMeter.setRelativeZero", {"enabled": False})
            self.assertFalse(inst.zero_enabled)
            supply = SimpleNamespace(is_connected=True, output_enabled=True)
            with patch.object(
                station, "connect_power_supply", side_effect=lambda: setattr(station, "power_supply_controller", supply),
            ):
                self.backend.dispatch("powerSupply.connect", {"workflow": "automatic"})
            with patch.object(station, "_run_automatic"):
                self._expect_reading("automatic.start", {"sn": "GENTEC-TEST", "outputDir": str(self.output_dir)})

    def test_replaced_probe_blocks_acquisition_and_zero_before_writing_settings(self) -> None:
        inst = GentecVisaInstrument("INTEGRA")
        station = self.backend.runtime
        failed = threading.Event()
        handle_failure = station._on_power_failed

        def record_failure(message):
            handle_failure(message)
            failed.set()

        with simulated_visa(inst) as (manager, _release):
            self._discover(manager)
            inst.replies["*STS"] = tuple(row.replace("39 31", "39 32") for row in STATUS)
            with (
                patch("combined_test.devices._list_power_meter_serial_resources", return_value=[RESOURCE]),
                patch.object(station, "_on_power_failed", side_effect=record_failure),
            ):
                try:
                    self.backend.dispatch("powerMeter.start", {})
                    self.assertTrue(failed.wait(3.0))
                    self.assertIn("当前 299672", station.power_meter_error)
                finally:
                    station.stop_power_meter()
            with self.assertRaisesRegex(RuntimeError, "序列号与配置不一致"):
                self.backend.dispatch("powerMeter.setRelativeZero", {"enabled": True})
        self.assertTrue(all(command in {"*VER", "*STS"} for command in inst.commands))
