"""Local names for instruments. Never use a display name as a connection or gain key."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
import re
from typing import Any


def port_locations() -> dict[str, str]:
    """Resolve USB ports only during discovery or a connection check, never on snapshot."""
    try:
        from serial.tools.list_ports import comports
        return {
            f"ASRL{p.device[3:]}::INSTR": p.location
            for p in comports() if p.device.upper().startswith("COM") and p.location
        }
    except (ImportError, OSError, ValueError):
        return {}


def resource_field(kind: str) -> str:
    return "ch341SelectedLocationPath" if kind == "ch341" else f"{kind}Resource"


@dataclass(frozen=True)
class Identity:
    kind: str
    resource: str
    serial: str = ""
    port: str = ""
    address: int = 0

    @property
    def key(self) -> str:
        if self.serial:
            return f"{self.kind}:sn:{self.serial}"
        return f"{self.kind}:port:{self.address}:{self.port or self.resource.upper()}"

    @classmethod
    def meter(cls, option: Any, locations: dict[str, str]) -> Identity:
        serial = str(option.serial_number or "").strip().upper()
        # Some CHLP-P heads return the entire NAME/SN/CAL line as their gain identity.
        # Only the alias uses the extracted SN. The original profile key stays untouched.
        if option.driver_kind == "caihuang":
            match = re.search(r"(?:^|\s)SN\s*[:=]\s*([^\s,;|]+)", serial)
            if match:
                serial = match[1]
        port = "" if serial else locations.get(option.resource, "")
        return cls(option.driver_kind, option.resource, serial, port)

    @classmethod
    def supply(cls, kind: str, resource: str, config: dict, locations: dict, serials: dict) -> Identity:
        if kind == "cotek":
            return cls(kind, resource, serials[resource].serial_number.strip().upper())
        if kind == "ch341":
            return cls(kind, resource, port=resource)
        return cls(kind, resource, port=locations.get(resource, ""),
                   address=config["ruAddress"] if kind == "ru" else 0)


class DeviceAliases:
    """Station lock protects scans, names and the last selected named device of each kind."""

    def __init__(self, backend: Any):
        self.backend = backend
        data = backend.settings.get("runtime/deviceAliases", {}, dict)
        names = data.get("names")
        self.names = {
            key: name for key, name in names.items()
            if isinstance(key, str) and isinstance(name, str) and name.strip()
        } if isinstance(names, dict) else {}
        self.pins: dict[str, Identity] = {}
        selected = data.get("selected")
        for kind, item in selected.items() if isinstance(selected, dict) else ():
            try:
                row = Identity(**item)
                if row.key in self.names:
                    self.pins[kind] = row
            except (TypeError, AttributeError):
                continue
        self.scans: dict[str, list[Identity]] = {}

    def install(self, kind: str, rows: list[Identity]) -> Identity | None:
        self.scans[kind] = rows
        pin = self.pins.get(kind)
        if pin:
            matches = [row for row in rows if row.key == pin.key]
            if len(matches) == 1:
                return matches[0]
        return None

    def snapshot(self, kind: str) -> dict:
        pin = self.pins.get(kind)
        remembered = pin and self.backend.configuration[resource_field(kind)] == pin.resource
        if kind == "az" and pin and pin.address:
            remembered = remembered and self.backend.configuration["azAddress"] == pin.address
        rows = self.scans.get(kind, [pin] if remembered else [])
        if kind == "powerMeter" and not rows and kind not in self.scans:
            rows = [Identity.meter(option, {}) for option in self.backend.power_meter_options]
        counts = Counter(row.key for row in rows)
        return {
            "identities": [
                {**asdict(row), "key": row.key, "name": self.names.get(row.key, ""),
                 "conflict": counts[row.key] > 1, "remembered": kind not in self.scans}
                for row in rows
            ],
            "missingAlias": self.names[pin.key] if pin and counts[pin.key] != 1 else "",
        }

    def selected(self, kind: str) -> Identity | None:
        resource = self.backend.configuration[resource_field(kind)]
        return next((row for row in self.scans.get(kind, []) if row.resource == resource
                     and (kind != "az" or row.address == self.backend.configuration["azAddress"])), None)

    def save(self, values: dict) -> None:
        # Publish new pins only after the configuration and names reach disk together.
        pins = dict(self.pins)
        for kind in ("powerMeter", self.backend.runtime.power_supply_kind):
            row = self.selected(kind)
            if row and row.key in self.names:
                pins[kind] = row
            elif row or (kind in pins and pins[kind].key not in self.names):
                pins.pop(kind, None)
        values["runtime/deviceAliases"] = {
            "names": self.names,
            "selected": {kind: asdict(row) for kind, row in pins.items()},
        }
        self.backend.settings.update(values, remove_keys=("runtime/stations",))
        self.pins = pins

    def rename(self, params: dict) -> None:
        backend = self.backend
        backend.validate_runtime_target(params)
        station = backend.runtime
        name = params.get("name")
        if not isinstance(name, str) or len(name.strip()) > 24 or any(not c.isprintable() for c in name):
            raise ValueError("名称最多 24 个字符，请勿输入控制字符")
        name = name.strip()
        with station._lock:
            if params.get("device") == "powerMeter":
                kind = "powerMeter"
                if station.power_meter_reader or backend.power_meter_detect_thread:
                    raise ValueError("请先停止功率采集并等待识别结束")
            elif params.get("device") == "powerSupply":
                kind = station.power_supply_kind
                if station.power_supply_controller or backend.power_supply_detect_thread:
                    raise ValueError("请先断开电源并等待识别结束")
            else:
                raise ValueError("请选择功率计或电源")
            row = self.selected(kind)
            if (not row or row.resource != params.get("resource") or row.key != params.get("key")
                    or sum(item.key == row.key for item in self.scans[kind]) != 1):
                raise ValueError("设备身份变化或重复，请重新识别并核对")
            if name and any(k != row.key and v.casefold() == name.casefold() for k, v in self.names.items()):
                raise ValueError("此名称已用于其他设备，请换一个名称")
            previous = self.names
            self.names = dict(previous)
            if name:
                self.names[row.key] = name
            else:
                self.names.pop(row.key, None)
            try:
                backend._persist_configuration()
            except Exception:
                self.names = previous
                raise

    def check(self, kind: str, config: dict, *, verify_port: bool = True) -> Identity | None:
        row = self.selected(kind)
        pin = self.pins.get(kind)
        if row and sum(item.key == row.key for item in self.scans[kind]) != 1:
            raise ValueError("设备身份重复，请核对后重新识别")
        if kind == "az" and kind in self.scans and not row:
            raise ValueError("未识别到所选格平串口和地址，请重新识别")
        if not pin:
            return None
        resource = config[resource_field(kind)]
        if (resource != pin.resource or (kind in self.scans and (not row or row.key != pin.key))
                or (kind == "ru" and pin.address != config["ruAddress"])
                or (kind == "az" and pin.address and pin.address != config["azAddress"])):
            raise ValueError("绑定设备缺失或身份不符，请重新识别")
        if verify_port and pin.port and kind != "ch341" and port_locations().get(resource) != pin.port:
            raise ValueError("绑定的 USB 端口已变化，请重新识别")
        return pin

    def recovered_meter(self, option: Any) -> None:
        rows = self.scans.get("powerMeter", [])
        previous = self.backend.configuration["powerMeterResource"]
        row = Identity.meter(option, {})
        pin = self.pins.get("powerMeter")
        if pin and row.key != pin.key:
            raise RuntimeError("重新连接的功率计与绑定身份不符，请重新识别")
        self.scans["powerMeter"] = [
            item for item in rows if item.resource not in (previous, option.resource)
        ] + [row]
