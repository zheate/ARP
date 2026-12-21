"""COTEK AEK-3000-200 ORing Diode, two-wire RS485 (AE/AEK manual §§6–8)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
from time import monotonic
from typing import Any, Callable

from tools.visa_session import acquire_visa_resource_manager, release_visa_resource_manager

COTEK_BAUD_RATE = 4800
COTEK_MAX_VOLTAGE_V = 200.0
COTEK_MAX_CURRENT_A = 15.0
_IDENTITY_TTL_S = 300.0


@dataclass(frozen=True)
class CotekIdentity:
    """Proof of a full model/rating check. Never cache live state or an open port."""

    resource: str
    address: int
    serial_number: str
    verified_at: float

    def recent_for(self, resource: str, address: int) -> bool:
        return (self.resource == resource and self.address == address
                and 0 <= monotonic() - self.verified_at < _IDENTITY_TTL_S)


class CotekPowerSupply:
    """A single addressed supply. StationRuntime owns the I/O lock."""

    def __init__(self, resource: str, address: int = 1, *, timeout_ms: int = 1000,
                 check_enable: Callable[[], None] | None = None,
                 identity: CotekIdentity | None = None) -> None:
        self.resource = resource.strip()
        if not re.fullmatch(r"ASRL\d+::INSTR", self.resource, re.IGNORECASE):
            raise ValueError("COTEK 需要 RS485 串口资源（ASRL...::INSTR）")
        if type(address) is not int or not 0 <= address <= 7:
            raise ValueError("COTEK 地址必须是 0–7 的整数")
        self.address = address
        self.timeout_ms = timeout_ms
        self._check_enable = check_enable
        self.is_connected = False
        self.output_enabled: bool | None = None
        self.identity = identity
        self.applied_voltage_v: float | None = None
        self._port: Any = None
        self._manager: Any = None

    @property
    def serial_number(self) -> str:
        return self.identity.serial_number if self.identity else ""

    def _open(self) -> None:
        from pyvisa.constants import ControlFlow, Parity, SerialTermination, StopBits

        self._manager = acquire_visa_resource_manager()
        self._port = port = self._manager.open_resource(self.resource)
        port.timeout = self.timeout_ms
        port.baud_rate, port.data_bits = COTEK_BAUD_RATE, 8
        port.parity, port.stop_bits = Parity.none, StopBits.one
        port.flow_control = ControlFlow(0)
        port.read_termination = "\n"
        port.write_termination = "\r\n"
        port.end_input = SerialTermination.termination_char
        port.end_output = SerialTermination.none

    def _line(self) -> str:
        raw = self._port.read_raw()
        if not raw.endswith(b"\r\n") or not raw[:-2].isascii() or len(raw) > 128:
            raise RuntimeError("COTEK 响应格式错误，请检查 RS485 接线与串口参数")
        return raw[:-2].decode("ascii").strip()

    def _exchange(self, command: str, *, query: bool = False) -> str:
        # Queries return a data line AND a separate acknowledgement. Never let
        # a leftover acknowledgement satisfy the next command or replay a write.
        from pyvisa.constants import BufferOperation

        if self._port is None:
            raise RuntimeError("COTEK 串口未连接")
        try:
            self._port.flush(BufferOperation.discard_read_buffer)
            self._port.write(command)
            first = self._line()
            if first in {"?>", "!>"}:
                raise RuntimeError(f"电源拒绝指令（{first}）")
            if query and (not first or first == "=>"):
                raise RuntimeError("缺少回读数据")
            ack = self._line() if query else first
            if ack != "=>":
                raise RuntimeError(f"未收到有效确认（{ack!r}）")
            return first
        except Exception as exc:
            raise RuntimeError(f"COTEK {command} 通讯失败：{exc}") from exc

    def _query(self, command: str) -> str:
        return self._exchange(command, query=True)

    def _verify_model(self) -> None:
        device = self._query("DEVI?")
        match = re.fullmatch(r"(\d{1,2}):\s*COTEK,\s*AEK Series,.*", device, re.I)
        if not match or int(match[1]) != self.address:
            raise RuntimeError(f"COTEK 地址或系列不匹配：{device}")
        model = self._query("INFO 1").rstrip(", ")
        rated = self._query("RATE?")
        limits = re.fullmatch(r"(\d+(?:\.\d+)?)\s*V\s+(\d+(?:\.\d+)?)\s*A", rated, re.I)
        if (model not in {"AEK-3000", "AEK-3000-200"} or not limits
                or float(limits[1]) != COTEK_MAX_VOLTAGE_V or float(limits[2]) != COTEK_MAX_CURRENT_A):
            raise RuntimeError(f"仅支持 COTEK AEK-3000-200（200 V / 15 A），实际为 {model} {rated}")

    def _identify(self) -> CotekIdentity:
        self._exchange(f"ADDS {self.address}")
        previous = self.identity
        reuse = previous is not None and previous.recent_for(self.resource, self.address)
        if not reuse:
            self._verify_model()
        serial = self._query("INFO 5").rstrip(", ")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", serial):
            raise RuntimeError("COTEK 序列号无效")
        if reuse and previous is not None:
            if serial != previous.serial_number:
                raise RuntimeError("COTEK 序列号与上次识别不符，请重新识别电源")
            return previous  # A reconnect must not extend the verification window.
        return CotekIdentity(self.resource, self.address, serial, monotonic())

    def connect_device(self, _index: int = 0) -> tuple[bool, str]:
        if self.is_connected:
            return True, self.serial_number
        try:
            self._open()
            self.identity = self._identify()
            self.output_enabled = self._power_state() in (1, 3)
            self.is_connected = True
            return True, f"COTEK AEK-3000-200 | {self.resource} | 地址 {self.address} | SN {self.serial_number}"
        except Exception as exc:
            self.disconnect_device()
            return False, f"连接 COTEK 失败：{exc}"

    def disconnect_device(self) -> bool:
        port, manager = self._port, self._manager
        self._port = self._manager = None
        self.identity = None
        self.is_connected = False
        self.applied_voltage_v = None
        self.output_enabled = None
        try:
            if port is not None:
                port.close()
        finally:
            if manager is not None:
                release_visa_resource_manager(manager)
        return True

    def _power_state(self) -> int:
        value = self._query("POWER 2")
        if value not in {"0", "1", "2", "3"}:
            raise RuntimeError(f"COTEK 输出状态无效：{value}")
        return int(value)

    def _read_number(self, command: str, unit: str) -> float:
        reply = self._query(command)
        match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*" + unit + "?", reply, re.I)
        if not match:
            raise RuntimeError(f"COTEK {command} 读数无效：{reply}")
        return float(match[1])

    @staticmethod
    def _encode(value: float, maximum: float, unit: str) -> str:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number <= maximum:
            raise ValueError(f"COTEK 设定范围为 0–{maximum:g} {unit}")
        if number != number.quantize(Decimal("0.01")):
            raise ValueError(f"COTEK 设定值最多支持两位小数（{unit}）")
        return f"{abs(number):.2f}"

    @classmethod
    def validate_current(cls, value: float) -> None:
        cls._encode(value, COTEK_MAX_CURRENT_A, "A")

    def _set_verified(self, command: str, value: float, limit: float, unit: str) -> None:
        encoded = self._encode(value, limit, unit)
        self._exchange(f"{command} {encoded}")
        actual = self._read_number(f"{command}?", unit)
        if actual != value:
            raise RuntimeError(f"COTEK {command} 设定 {encoded} {unit}，回读 {actual:g} {unit}")

    def set_output_voltage(self, value: float) -> None:
        self.applied_voltage_v = None
        self._set_verified("SV", value, COTEK_MAX_VOLTAGE_V, "V")
        self.applied_voltage_v = value

    def set_output_current(self, value: float) -> None:
        if value > 0 and self.output_enabled is not True:
            raise ValueError("请先开启 COTEK 输出")
        self._set_verified("SI", value, COTEK_MAX_CURRENT_A, "A")

    def require_voltage(self, configured: float) -> None:
        if not configured or self.applied_voltage_v != configured:
            raise ValueError("请先设置并确认 COTEK 输出电压（大于 0 V）")

    def set_output_enabled(self, enabled: bool) -> None:
        if enabled:
            if self.output_enabled is not False:
                raise ValueError("请先确认 COTEK 输出已关闭")
            self.require_voltage(self.applied_voltage_v or 0.0)
            if self._power_state() not in (0, 2):
                raise RuntimeError("COTEK 开启前输出状态异常")
            if self._read_number("SV?", "V") != self.applied_voltage_v or self._read_number("SI?", "A") != 0:
                raise RuntimeError("COTEK 开启前电压设定不一致或电流设定未归零")
            # A stop may have invalidated this request during any preflight query.
            if self._check_enable is not None:
                self._check_enable()
        # POWER 0/1 enters remote mode. An ACK alone cannot confirm the switch.
        self.output_enabled = None
        self._exchange(f"POWER {int(enabled)}")
        actual = self._power_state()
        if actual != (3 if enabled else 2):
            raise RuntimeError(f"COTEK 输出状态回读不符（POWER 2 返回 {actual}）")
        self.output_enabled = enabled

    def read_output_current(self) -> float:
        return self._read_number("RI?", "A")

    def read_output_voltage(self) -> float:
        return self._read_number("RV?", "V")


def probe_cotek_serial_resource(resource: str, *, address: int) -> CotekIdentity | None:
    supply = CotekPowerSupply(resource, address, timeout_ms=350)
    try:
        supply._open()
        return supply._identify()
    except Exception:
        return None
    finally:
        supply.disconnect_device()
