"""RS-232 driver for the Wuhan Talent TLTP-TEC1210-2 (manual pp. 6–8)."""

from contextlib import contextmanager
from decimal import Decimal
import re
import time
from typing import Any, Callable, Iterator

from tools.visa_session import visa_resource_manager

TEC_CHANNELS = (1, 2)
MIN_TEMPERATURE_C = -40
MAX_TEMPERATURE_C = 100


def list_tec_serial_resources() -> list[str]:
    with visa_resource_manager() as manager:
        return sorted(manager.list_resources("ASRL?*::INSTR"))


def _xor(payload: bytes) -> int:
    checksum = 0
    for byte in payload:
        checksum ^= byte
    return checksum


def _request(payload: bytes) -> bytes:
    # The supplied protocol example uses device address 00.
    return b"\xaa\xbb\x00" + bytes([len(payload)]) + payload + bytes([_xor(payload)]) + b"\xef\xf0"


def _temperature_payload(value: float) -> bytes:
    cents = Decimal(str(value)) * 100
    if cents != cents.to_integral_value():
        raise ValueError("TEC 目标温度最多保留两位小数")
    return bytes([int(cents < 0)]) + abs(int(cents)).to_bytes(2, "big")


def _decode_temperature(data: bytes) -> float:
    if data[0] not in (0, 1):
        raise RuntimeError("TEC 回读温度的符号字节无效")
    return (-1 if data[0] else 1) * int.from_bytes(data[1:], "big") / 100


class TecController:
    def __init__(self, port: Any) -> None:
        self._port = port

    @classmethod
    @contextmanager
    def open(cls, resource: str) -> Iterator["TecController"]:
        from pyvisa.constants import AccessModes, ControlFlow, Parity, SerialTermination, StopBits

        if not re.fullmatch(r"ASRL\d+::INSTR", resource):
            raise ValueError("请选择有效的 TEC 串口资源")
        with visa_resource_manager() as manager:
            port = manager.open_resource(resource, access_mode=AccessModes.exclusive_lock, open_timeout=300)
            try:
                port.timeout = 300
                port.baud_rate, port.data_bits = 115200, 8
                port.parity, port.stop_bits = Parity.none, StopBits.one
                port.flow_control = ControlFlow.none
                port.read_termination = port.write_termination = None
                port.end_input = port.end_output = SerialTermination.none
                yield cls(port)
            finally:
                port.close()

    def _send(self, payload: bytes) -> None:
        frame = _request(payload)
        if self._port.write_raw(frame) != len(frame):
            raise RuntimeError("TEC 串口发送不完整")

    def _receive(self) -> bytes:
        header = bytes(self._port.read_bytes(4))
        if len(header) != 4 or header[:3] != b"\xcc\xdd\x00" or not 1 <= header[3] <= 5:
            raise RuntimeError("TEC 回读帧头、地址或长度无效")
        length = header[3]
        body = bytes(self._port.read_bytes(length + 3))
        payload = body[:length]
        if len(body) != length + 3 or body[length:] != bytes([_xor(payload), 0xEF, 0xF0]):
            raise RuntimeError("TEC 回读校验或帧尾无效")
        return payload

    def _query(self, command: int, channel: int | None, size: int, *, write: bytes | None = None) -> bytes:
        from pyvisa.constants import BufferOperation

        self._port.flush(BufferOperation.discard_read_buffer)
        query = bytes([command]) if channel is None else bytes([command, channel])
        if write is not None:
            self._send(write)
            time.sleep(0.02)
        self._send(query)
        response = self._receive()
        if write is not None and response[:1] == write[:1]:
            if response != write:
                raise RuntimeError("TEC 写入回执无效")
            response = self._receive()
        if not response.startswith(query) or len(response) != len(query) + size:
            raise RuntimeError("TEC 回读命令、通道或数据长度不匹配")
        return response[len(query):]

    def read_temperature(self, command: int, channel: int) -> float:
        return _decode_temperature(self._query(command, channel, 3))

    def read_enabled(self, channel: int, *, write: bytes | None = None) -> bool:
        result = self._query(0xB9, channel, 1, write=write)[0]
        if result not in (0, 1):
            raise RuntimeError("TEC 回读控温状态无效")
        return bool(result)

    def read_alarms(self) -> bytes:
        return self._query(0xBB, None, 2)

    def set_temperature(self, channel: int, target: float, check_command: Callable[[], None]) -> None:
        data = _temperature_payload(target)
        low = max(MIN_TEMPERATURE_C, self.read_temperature(0xB3, channel))
        high = min(MAX_TEMPERATURE_C, self.read_temperature(0xB2, channel))
        if not low <= target <= high:
            raise ValueError(f"TEC 通道 {channel} 目标温度必须在 {low:g}～{high:g} °C 内")
        check_command()
        if self._query(0xB1, channel, 3, write=bytes([0xA1, channel]) + data) != data:
            raise RuntimeError(f"TEC 通道 {channel} 目标温度回读不匹配")

    def set_enabled(self, channel: int, enabled: bool) -> None:
        if self.read_enabled(channel, write=bytes([0xA9, channel, int(enabled)])) != enabled:
            raise RuntimeError(f"TEC 通道 {channel} 控温状态回读不匹配")
