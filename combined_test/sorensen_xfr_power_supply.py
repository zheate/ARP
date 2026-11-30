"""Sorensen XFR 150-18 with the MRA RS-232 interface (TM-RSRF-01XN)."""

from __future__ import annotations

import math
import re
from typing import Any

from tools.visa_session import acquire_visa_resource_manager, release_visa_resource_manager, visa_resource_manager

XFR_BAUD_RATES = (75, 150, 300, 600, 1200, 2400, 4800, 9600)
XFR_MAX_VOLTAGE_V = 150.0
_XFR_ID = re.compile(r"ID\s+(?:XFR[\s-]*)?150\s*-\s*18(?=\D|$)", re.IGNORECASE)


def _open_port(manager: Any, resource: str, baud_rate: int, timeout_ms: int) -> Any:
    from pyvisa.constants import ControlFlow, Parity, SerialTermination, StopBits

    if not re.fullmatch(r"ASRL\d+::INSTR", resource, re.IGNORECASE):
        raise ValueError("XFR 电源需要 RS-232 串口资源（ASRL...::INSTR）")
    if baud_rate not in XFR_BAUD_RATES:
        raise ValueError("XFR 波特率不在手册支持范围内")
    # Allow time for the request and response at the slower rear-panel settings.
    port = manager.open_resource(resource)
    try:
        port.timeout = max(timeout_ms, math.ceil(400_000 / baud_rate))
        port.baud_rate = baud_rate
        port.data_bits, port.parity, port.stop_bits = 8, Parity.none, StopBits.one
        port.flow_control = ControlFlow(0)
        port.read_termination = port.write_termination = "\n"
        port.end_input = SerialTermination.termination_char
        port.end_output = SerialTermination.none
    except Exception:
        port.close()
        raise
    return port


def _read_identity(port: Any) -> str:
    identity = port.query("ID?").strip()
    if not _XFR_ID.match(identity):
        raise ValueError(f"串口设备不是 XFR 150-18：{identity}")
    return identity


def probe_xfr_serial_resource(resource: str, *, baud_rate: int = 9600) -> bool:
    """Identify by model before allowing a station to send any setting."""
    with visa_resource_manager() as manager:
        try:
            with _open_port(manager, resource, baud_rate, 300) as port:
                _read_identity(port)
        except Exception:
            return False
    return True


class SorensenXfrPowerSupply:
    """Owned by the station, which serializes commands and confirms shutdown."""

    def __init__(self, resource: str, baud_rate: int = 9600) -> None:
        self.resource = resource.strip()
        self.baud_rate = baud_rate
        self.is_connected = False
        self.output_enabled = False
        self.maximum_voltage_v = XFR_MAX_VOLTAGE_V
        self._port: Any = None
        self._manager: Any = None

    def connect_device(self, _index: int = 0) -> tuple[bool, str]:
        if self.is_connected:
            return True, self.resource
        try:
            self._manager = acquire_visa_resource_manager()
            self._port = _open_port(self._manager, self.resource, self.baud_rate, 1000)
            identity = _read_identity(self._port)
            # The MRA card can start with OUT enabled. Require an explicit
            # operator action after connecting, even if the unit booted in remote mode.
            self.set_output_enabled(False)
            if self._query_state("HOLD"):
                raise RuntimeError("请先关闭 XFR 电源的 HOLD 模式")
            self.maximum_voltage_v = self._read_limit("VMAX", "V", XFR_MAX_VOLTAGE_V)
            self.is_connected = True
            self.set_output_current(0.0)
            self.set_output_voltage(0.0)
            return True, f"{identity} | {self.resource}"
        except Exception as exc:
            self.disconnect_device()
            return False, f"连接 XFR 150-18 失败：{exc}"

    def disconnect_device(self) -> bool:
        port, manager = self._port, self._manager
        self._port = self._manager = None
        self.is_connected = False
        try:
            if port is not None:
                port.close()
        finally:
            if manager is not None:
                release_visa_resource_manager(manager)
        return True

    def _query(self, command: str) -> str:
        if self._port is None:
            raise RuntimeError("XFR 电源未连接")
        response = self._port.query(f"{command}?").strip()
        fields = response.split(maxsplit=1)
        if len(fields) != 2 or fields[0].upper() != command:
            raise RuntimeError(f"XFR {command}? 响应无效：{response}")
        return fields[1]

    def _query_state(self, command: str) -> bool:
        state = self._query(command)
        if state not in {"0", "1"}:
            raise RuntimeError(f"XFR {command}? 返回无效状态：{state}")
        return state == "1"

    def _read_number(self, command: str, unit: str) -> float:
        response = self._query(command)
        match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)\s*([mM]?" + unit + r")?",
                             response, re.IGNORECASE)
        if match:
            value = float(match[1])
            if math.isfinite(value):
                return value / 1000 if match[2] and len(match[2]) == 2 else value
        raise RuntimeError(f"XFR {command}? 返回无效读数：{response}")

    def _read_limit(self, command: str, unit: str, rated: float) -> float:
        value = self._read_number(command, unit)
        if not 0 <= value <= rated:
            raise RuntimeError(f"XFR {command}? 返回无效限值：{value:g} {unit}")
        return value

    def read_output_voltage(self) -> float:
        return self._read_number("VOUT", "V")

    def read_output_current(self) -> float:
        return self._read_number("IOUT", "A")

    def set_output_enabled(self, enabled: bool) -> None:
        if self._port is None:
            raise RuntimeError("XFR 电源未连接")
        if enabled:
            # Treat a lost enable acknowledgement as potentially energized.
            self.output_enabled = True
        self._port.write(f"OUT {int(enabled)}")
        actual = self._query_state("OUT")
        if actual != enabled:
            self.output_enabled = True
            raise RuntimeError("XFR 输出状态回读与设定不一致")
        self.output_enabled = actual

    @staticmethod
    def _encode_setpoint(value: float, maximum: float | None, unit: str) -> str:
        if not math.isfinite(value) or value < 0:
            raise ValueError("XFR 设定值必须是非负有限数")
        if maximum is not None and value > maximum:
            raise ValueError(f"XFR 设定值必须在 0–{maximum:g} {unit} 范围内")
        encoded = format(value or 0.0, ".4g")
        if not math.isclose(value, float(encoded), rel_tol=1e-12):
            raise ValueError(f"XFR 设定值最多支持 4 位有效数字：{value:g} {unit}")
        return encoded

    def validate_current(self, value: float) -> None:
        self._encode_setpoint(value, None, "A")

    def _write_setpoint(self, command: str, value: float, maximum: float | None, unit: str) -> None:
        if not self.is_connected:
            raise RuntimeError("XFR 电源未连接")
        encoded = self._encode_setpoint(value, maximum, unit)
        self._port.write(f"{command} {encoded}")
        error = self._query("ERR")
        if error != "0":
            raise RuntimeError(f"XFR 拒绝 {command} 指令：ERR {error}")

    def set_output_voltage(self, value: float) -> None:
        self._write_setpoint("VSET", value, self.maximum_voltage_v, "V")

    def set_output_current(self, value: float) -> None:
        self._write_setpoint("ISET", value, None, "A")
