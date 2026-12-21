"""Exercise the real dispatcher and settings file with simulated discovery results."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from combined_test.ch341_ports import Ch341DeviceDescriptor
from combined_test.cotek_power_supply import CotekIdentity
from combined_test.models import PowerMeterOption
from tauri_bridge.headless_backend import HeadlessBackend
from tauri_bridge.settings import JsonSettings


def meter(port, serial="22080605", date="2022-08-13"):
    raw = f"NAME:W500-CA-40 SN:{serial} CAL:{date}"
    return PowerMeterOption(port, "Caihuang CHLP-P", raw, "caihuang", raw)


class DeviceAliasTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "settings.json"
        self.restart()

    def restart(self):
        self.backend = HeadlessBackend(JsonSettings(self.path))
        self.addCleanup(self.backend.export_worker.graceful_stop, timeout_s=5)
        self.dispatch = self.backend.dispatch

    def scan_meters(self, *options, locations=None):
        def emit(thread):
            thread.detected.emit(list(options))
            thread.finished.emit()
        with patch("tauri_bridge.device_discovery.PowerMeterDetectThread.start", emit), \
                patch("tauri_bridge.device_discovery.port_locations", return_value=locations or {}):
            return self.dispatch("device.refresh", {"device": "powerMeter"})["devices"]["powerMeter"]

    def scan_supply(self, kind, resources, locations=None, serials=None):
        def run(thread):
            thread.run()
            thread.finished.emit()
        if self.backend.runtime.power_supply_kind != kind:
            self.dispatch("app.configure", {"powerSupplyKind": kind})
        with patch("tauri_bridge.device_discovery._DeviceDiscoveryThread.start", run), \
                patch("tauri_bridge.device_discovery.port_locations", return_value=locations or {}), \
                patch("tauri_bridge.device_discovery.list_tdk_serial_resources", return_value=resources), \
                patch("tauri_bridge.device_discovery.scan_ch341_devices", return_value=resources), \
                patch("tauri_bridge.device_discovery.probe_tdk_serial_resource", return_value=True), \
                patch("tauri_bridge.device_discovery.probe_ru_serial_resource", return_value=True), \
                patch("tauri_bridge.device_discovery.probe_xfr_serial_resource", return_value=True), \
                patch("tauri_bridge.device_discovery.probe_cotek_serial_resource",
                      side_effect=lambda resource, address: CotekIdentity(resource, address, serials[resource], 0)):
            return self.dispatch("device.refresh", {"device": "powerSupply"})["devices"]["powerSupply"]

    def rename(self, device, name, index=0):
        row = self.backend.snapshot()["devices"][device]["identities"][index]
        return self.dispatch("device.rename", {
            "device": device, "key": row["key"], "resource": row["resource"], "name": name,
        })["devices"][device]

    def test_caihuang_alias_follows_serial_not_calibration_or_gain_key(self):
        original = meter("ASRL15::INSTR")
        self.scan_meters(original)
        before = self.backend.settings.get("runtime/deviceProfiles")
        row = self.rename("powerMeter", " 1号功率计 ")["identities"][0]
        self.assertEqual((row["name"], row["serial"]), ("1号功率计", "22080605"))
        self.assertEqual(before, self.backend.settings.get("runtime/deviceProfiles"))
        self.assertEqual(self.backend.configuration["powerMeterSerialNumber"], original.serial_number)
        self.restart()
        with patch.object(self.backend.discovery, "_refresh_spectrometer"):
            self.backend.start_remembered_device_discovery()
        self.assertEqual(self.backend.snapshot()["devices"]["powerMeter"]["identities"][0]["name"], "1号功率计")
        moved = meter("ASRL4::INSTR", date="2026-05-01")
        scan = self.scan_meters(meter(original.resource, "OTHER"), moved)
        self.assertEqual([r["name"] for r in scan["identities"]], ["", "1号功率计"])
        self.assertEqual(self.backend.configuration["powerMeterResource"], moved.resource)
        self.assertEqual(self.backend.configuration["powerMeterSerialNumber"], moved.serial_number)

    def test_missing_or_duplicate_probe_never_falls_back(self):
        first = meter("ASRL1::INSTR")
        self.scan_meters(first)
        self.rename("powerMeter", "探头甲")
        for options in [[], [meter(first.resource, "OTHER")], [first, meter("ASRL2::INSTR")]]:
            result = self.scan_meters(*options)
            self.assertEqual(result["missingAlias"], "探头甲")
            self.assertEqual(self.backend.configuration["powerMeterResource"], "")
            with self.assertRaisesRegex(ValueError, "请选择|请先选择"):
                self.dispatch("powerMeter.start", {})
        self.dispatch("app.configure", {"powerMeterResource": first.resource})
        with self.assertRaisesRegex(ValueError, "重复"):
            self.dispatch("powerMeter.start", {})
        with self.assertRaisesRegex(ValueError, "重复"):
            self.rename("powerMeter", "重复")
        self.assertEqual(self.scan_meters(first)["missingAlias"], "")

    def test_rename_conflict_reset_stale_command_and_failed_write(self):
        a, b = meter("ASRL1::INSTR"), meter("ASRL2::INSTR", "OTHER")
        self.scan_meters(a, b)
        self.rename("powerMeter", "Head A")
        self.dispatch("app.configure", {"powerMeterResource": b.resource})
        with self.assertRaisesRegex(ValueError, "身份"):
            self.rename("powerMeter", "Stale")
        with self.assertRaisesRegex(ValueError, "名称"):
            self.rename("powerMeter", "head a", 1)
        with self.assertRaisesRegex(ValueError, "24"):
            self.rename("powerMeter", "X" * 25, 1)
        self.rename("powerMeter", "Head B", 1)
        with patch.object(self.backend.settings, "flush", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.rename("powerMeter", "New", 1)
        self.assertEqual(self.backend.snapshot()["devices"]["powerMeter"]["identities"][1]["name"], "Head B")
        self.rename("powerMeter", "", 1)
        self.restart()
        rows = self.scan_meters(a, b)["identities"]
        self.assertEqual([row["name"] for row in rows], ["Head A", ""])

    def test_ch341_location_survives_new_index_and_restart(self):
        a = Ch341DeviceDescriptor(0, "iface", "USB-A")
        b = Ch341DeviceDescriptor(0, "iface2", "USB-B")
        self.scan_supply("ch341", [a])
        self.rename("powerSupply", "左电源")
        self.restart()
        self.assertEqual(self.backend.configuration["ch341SelectedLocationPath"], "USB-A")
        result = self.scan_supply("ch341", [b])
        self.assertEqual(result["missingAlias"], "左电源")
        self.assertFalse(self.backend.configuration["ch341SelectedLocationPath"])
        rows = self.scan_supply("ch341", [b, Ch341DeviceDescriptor(1, "iface3", "USB-A")])["identities"]
        self.assertEqual([r["name"] for r in rows], ["", "左电源"])
        self.assertEqual(self.backend.configuration["ch341SelectedLocationPath"], "USB-A")

    def test_serial_supplies_use_location_and_recheck_before_open(self):
        a, b = "ASRL1::INSTR", "ASRL5::INSTR"
        for kind in ("tdk", "ru", "xfr"):
            self.scan_supply(kind, [a], {a: "USB-A"})
            self.rename("powerSupply", kind)
            result = self.scan_supply(kind, [a, b], {a: "USB-B", b: "USB-A"})
            self.assertEqual(result["identities"][1]["name"], kind)
            self.assertEqual(self.backend.configuration[kind + "Resource"], b)
            with patch("tauri_bridge.device_aliases.port_locations", return_value={b: "USB-B"}):
                with self.assertRaisesRegex(ValueError, "USB"):
                    self.dispatch("powerSupply.connect", {})

    def test_cotek_rechecks_live_serial_even_after_restart(self):
        a, b = "ASRL1::INSTR", "ASRL5::INSTR"
        self.scan_supply("cotek", [a], serials={a: "PSU001"})
        self.rename("powerSupply", "工位电源")
        self.restart()
        with patch("tauri_bridge.station_runtime.CotekPowerSupply") as factory:
            supply = factory.return_value
            supply.connect_device.return_value = (True, "ok")
            supply.serial_number = "WRONG"
            with self.assertRaisesRegex(RuntimeError, "序列号"):
                self.dispatch("powerSupply.connect", {})
            supply.disconnect_device.assert_called_once()
            supply.read_output_current.assert_not_called()
        self.scan_supply("cotek", [a], serials={a: "OTHER"})
        self.assertFalse(self.backend.configuration["cotekResource"])
        self.scan_supply("cotek", [a, b], serials={a: "OTHER", b: "PSU001"})
        self.assertEqual(self.backend.configuration["cotekResource"], b)

    def test_replaced_named_meter_rejects_zero_before_writing(self):
        self.scan_meters(meter("ASRL1::INSTR"))
        self.rename("powerMeter", "A")
        with patch("tools.power_meter_mvp.CaihuangPowerMeter") as factory:
            instrument = factory.return_value
            instrument.test.return_value = "OK"
            instrument.probe_serial_number = "OTHER"
            with self.assertRaisesRegex(RuntimeError, "序列号"):
                self.dispatch("powerMeter.setRelativeZero", {"enabled": True})
            instrument.set_relative_zero.assert_not_called()
            instrument.close.assert_called_once()

    def test_failed_supply_rebind_cannot_drop_previous_pin_on_later_save(self):
        a, b = "ASRL1::INSTR", "ASRL2::INSTR"
        self.scan_supply("tdk", [a], {a: "USB-A"})
        self.rename("powerSupply", "工位1")
        with patch.object(self.backend.settings, "flush", side_effect=OSError("disk full")):
            self.scan_supply("tdk", [a, b], {a: "USB-B", b: "USB-A"})
        self.dispatch("app.configure", {"sn": "new"})
        self.assertEqual(self.backend.snapshot()["devices"]["powerSupply"]["missingAlias"], "工位1")
        with self.assertRaisesRegex(ValueError, "绑定设备"):
            self.dispatch("powerSupply.connect", {})
        self.scan_supply("tdk", [a, b], {a: "USB-B", b: "USB-A"})
        self.assertEqual(self.backend.configuration["tdkResource"], b)

    def test_fieldbest_without_usb_location_uses_port_only(self):
        def field(port):
            return PowerMeterOption(port, "FieldBest", "", "fieldbest", "")
        self.scan_meters(field("ASRL1::INSTR"))
        self.rename("powerMeter", "固定表头")
        scan = self.scan_meters(field("ASRL2::INSTR"))
        self.assertEqual(scan["missingAlias"], "固定表头")
        self.assertEqual(scan["identities"][0]["name"], "")
        self.assertEqual(self.scan_meters(field("ASRL1::INSTR"))["identities"][0]["name"], "固定表头")
