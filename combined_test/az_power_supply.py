"""GreatBing AZ3000-250, AZ RS485 application manual V1.0, figures 1-3 and §5."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
import re
import threading
from typing import Any, Callable

from combined_test.az_bus import AzBusPool

AZ_BAUD_RATES = (4800, 9600, 19200, 38400, 115200)
AZ_MAX_VOLTAGE_V = 250
AZ_MAX_CURRENT_A = 12
MODE, CURRENT, VOLTAGE, OUTPUT = 0x1C, 0x1D, 0x1F, 0x21
MEASURED_CURRENT, LOCAL_VOLTAGE, ALARMS = 0x2E, 0x30, 0x37


@dataclass(frozen=True)
class AzIdentity:
    resource: str
    serial_number: str
    address: int


class AzPowerSupply:
    label = "格平 AZ3000-250"

    def __init__(self, resource: str, baud_rate: int = 9600, address: int = 1, *,
                 timeout_ms: int = 600, check_enable: Callable[[], None] | None = None,
                 resource_manager_factory: Callable[[], Any] | None = None, bus_pool=None) -> None:
        if not re.fullmatch(r"ASRL\d+::INSTR", resource.strip(), re.I):
            raise ValueError("格平需要 RS485 串口资源（ASRL...::INSTR）")
        if type(address) is not int or not 1 <= address <= 15:
            raise ValueError("格平地址必须为 1–15，禁止广播地址 0")
        if baud_rate not in AZ_BAUD_RATES:
            raise ValueError("格平波特率不在手册支持范围内")
        self.resource = resource.strip().upper()
        self.baud_rate, self.address, self.timeout_ms = baud_rate, address, timeout_ms
        self._pool = bus_pool or AzBusPool(resource_manager_factory)
        self._session = None
        self._exchange = None
        self._lock = threading.RLock()
        self.is_connected = False
        self._check_enable = check_enable
        self._remote = False
        self.serial_number = ""
        self.output_enabled: bool | None = None
        self.applied_voltage_v: float | None = None

    @contextmanager
    def _operation(self):
        with self._lock:
            if self._session is None:
                raise RuntimeError("格平电源未连接")
            with self._session.transaction(self.address) as exchange:
                self._exchange = exchange
                try:
                    yield
                finally:
                    self._exchange = None

    def disconnect_device(self) -> bool:
        with self._lock:
            if self._session is not None:
                self._session.close()
                self._session = None
            self.is_connected = False
            return True

    def _read(self, register: int, count: int = 1) -> int:
        return int.from_bytes(self._exchange(3, register, count)[1:], "big")

    def _flag(self, register: int) -> bool:
        value = self._read(register)
        if value not in (0, 1):
            raise RuntimeError(f"格平寄存器 0x{register:04X} 状态无效：{value}")
        return bool(value)

    def _text(self, register: int) -> str:
        return self._exchange(3, register, 8)[1:].strip(b"\x00 ").decode("ascii")

    def _identify(self) -> AzIdentity:
        model = self._text(0x60)
        if model != "AZ3000-250":
            raise RuntimeError(f"格平型号不匹配：{model!r}")
        if (self._read(0x3A, 2), self._read(0x3C, 2)) != (250000, 12000):
            raise RuntimeError("格平额定量程不匹配，要求 250 V / 12 A")
        serial = self._text(0x50)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", serial):
            raise RuntimeError("格平序列号无效")
        return AzIdentity(self.resource, serial, self.address)

    def connect_device(self, _index: int = 0) -> tuple[bool, str]:
        with self._lock:
            if not self.is_connected:
                try:
                    self._session = self._pool.open(self.resource, self.baud_rate, self.address, self.timeout_ms)
                    with self._operation():
                        self.serial_number = self._identify().serial_number
                        self.applied_voltage_v = None
                        self._remote = self._flag(MODE)
                        self.output_enabled = self._flag(OUTPUT)
                    self.is_connected = True
                except Exception as exc:
                    self.disconnect_device()
                    return False, f"连接格平失败（{self.resource}，地址 {self.address}）：{exc}"
            return True, f"{self.label} | {self.resource} | 地址 {self.address} | SN {self.serial_number}"

    def _write_verified(self, register: int, raw: int, count: int = 1) -> None:
        data = raw.to_bytes(count * 2, "big")
        self._exchange(0x10, register, count, bytes([len(data)]) + data)
        actual = self._read(register, count)
        if actual != raw:
            raise RuntimeError(f"格平 0x{register:04X} 设定 {raw}，回读 {actual}")

    @staticmethod
    def _encode(value: float, maximum: int, unit: str) -> int:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number <= maximum:
            raise ValueError(f"格平设定范围为 0–{maximum} {unit}")
        scaled = number * 1000
        if scaled != scaled.to_integral_value():
            raise ValueError(f"格平设定值最多支持三位小数（{unit}）")
        return int(scaled)

    @classmethod
    def validate_current(cls, value: float) -> None:
        cls._encode(value, AZ_MAX_CURRENT_A, "A")

    @classmethod
    def validate_plan_current(cls, value: float) -> None:
        if cls._encode(value, AZ_MAX_CURRENT_A, "A") % 10:
            raise ValueError("格平自动测试电流和下电步长必须为 0.01 A 的整数倍")

    def require_voltage(self, configured: float) -> None:
        if not configured or configured != self.applied_voltage_v:
            raise ValueError("请先设置并确认格平输出电压（大于 0 V）")

    def _require_ready(self) -> None:
        alarms = self._read(ALARMS, 2)
        if alarms:
            raise RuntimeError(f"格平电源告警 0x{alarms:08X}")
        if not self._flag(MODE):
            raise RuntimeError("格平未处于远程控制模式")
        self.require_voltage(self.applied_voltage_v or 0)
        if self._read(VOLTAGE, 2) != self._encode(self.applied_voltage_v, AZ_MAX_VOLTAGE_V, "V"):
            raise RuntimeError("格平电压设定已变化，请重新设置")

    def set_output_voltage(self, value: float) -> None:
        raw = self._encode(value, AZ_MAX_VOLTAGE_V, "V")
        with self._operation():
            if self.output_enabled is not False:
                raise ValueError("请先关闭格平输出，再设置电压")
            if self._flag(OUTPUT):
                self.output_enabled = True
                raise RuntimeError("格平输出已开启，请先关闭输出")
            self.applied_voltage_v = None
            if not self._flag(MODE):
                if self._check_enable:
                    self._check_enable()
                self._write_verified(MODE, 1)
            self._remote = True
            if self._flag(OUTPUT):
                self.output_enabled = True
                raise RuntimeError("格平远程模式下输出已开启，请先关闭输出")
            if self._check_enable:
                self._check_enable()
            self._write_verified(VOLTAGE, raw, 2)
            self.applied_voltage_v = value

    def set_output_current(self, value: float) -> None:
        raw = self._encode(value, AZ_MAX_CURRENT_A, "A")
        with self._operation():
            if raw:
                if self.output_enabled is not True:
                    raise ValueError("请先开启格平输出")
                self._require_ready()
                if not self._flag(OUTPUT):
                    raise RuntimeError("格平输出意外关闭")
                # A stop during preflight invalidates an increase, but must
                # not prevent the station from stepping down during shutdown.
                if self._check_enable and raw > self._read(CURRENT, 2):
                    self._check_enable()
            elif not self._remote and not self._flag(MODE) and not self._flag(OUTPUT):
                # A read-only connection to a local, idle unit must stay local.
                return
            self._write_verified(CURRENT, raw, 2)

    def set_output_enabled(self, enabled: bool) -> None:
        with self._operation():
            if enabled:
                if self.output_enabled is not False:
                    raise ValueError("请先确认格平输出已关闭")
                self._require_ready()
                if self._flag(OUTPUT) or self._read(CURRENT, 2):
                    raise RuntimeError("格平开启前输出未关闭或电流设定未归零")
                if self._check_enable:
                    self._check_enable()
            self.output_enabled = None
            if not enabled and not self._remote and not self._flag(MODE):
                if not self._flag(OUTPUT):
                    self.output_enabled = False
                    return
                self._write_verified(MODE, 1)
                self._remote = True
            self._write_verified(OUTPUT, int(enabled))
            self.output_enabled = enabled

    def read_output_voltage(self) -> float:
        with self._operation():
            return self._read(LOCAL_VOLTAGE, 2) / 1000

    def read_output_current(self) -> float:
        with self._operation():
            return self._read(MEASURED_CURRENT, 2) / 1000


def scan_az_serial_resource(resource: str, baud_rate: int, pool, report) -> list[AzIdentity]:
    probe = AzPowerSupply(resource, baud_rate, timeout_ms=300, bus_pool=pool)
    probe._session = pool.open(probe.resource, baud_rate, None, probe.timeout_ms)
    found = []
    errors = []
    try:
        for address in range(1, 16):
            report(f"正在识别格平 {resource} · 地址 {address:X}")
            probe.address = address
            try:
                with probe._operation():
                    found.append(probe._identify())
            except Exception as exc:
                if "VI_ERROR_TMO" not in str(exc):
                    errors.append(f"地址 {address:X} {exc}")
    finally:
        probe.disconnect_device()
    if not found:
        raise RuntimeError(errors[0] if errors else "无应答")
    return found
