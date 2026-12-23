"""Modbus RTU frames and 8N1 serial transport for instrument controllers."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from combined_test.runtime_logging import get_runtime_logger
from tools.visa_session import acquire_visa_resource_manager, release_visa_resource_manager

_LOGGER = get_runtime_logger("modbus_rtu")


def rtu_frame(payload: bytes) -> bytes:
    crc = 0xFFFF
    for byte in payload:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return payload + crc.to_bytes(2, "little")


class RtuSerial:
    """One request per transaction. No implicit write retries."""
    label: str

    def __init__(self, resource: str, baud_rate: int, address: int, timeout_ms: int,
                 resource_manager_factory: Callable[[], Any] | None) -> None:
        self.resource = resource
        self.baud_rate, self.address = int(baud_rate), int(address)
        self.timeout_ms = int(timeout_ms)
        self._factory = resource_manager_factory
        self._manager: Any = None
        self._instrument: Any = None
        self._lock = threading.RLock()
        self._last_exchange = 0.0
        self.is_connected = False

    def _open(self) -> None:
        self._manager = self._factory() if self._factory else acquire_visa_resource_manager()
        self._instrument = self._manager.open_resource(self.resource)
        from pyvisa.constants import Parity, StopBits, SerialTermination
        port = self._instrument
        port.timeout = self.timeout_ms
        port.baud_rate, port.data_bits = self.baud_rate, 8
        port.parity, port.stop_bits = Parity.none, StopBits.one
        port.read_termination = port.write_termination = None
        port.end_input = port.end_output = SerialTermination.none

    def disconnect_device(self) -> bool:
        """Release handles; the station must confirm safe output before calling."""
        with self._lock:
            port, manager = self._instrument, self._manager
            self._instrument = self._manager = None
            self.is_connected = False
            try:
                if port is not None:
                    port.close()
            finally:
                if manager is not None:
                    if self._factory:
                        manager.close()
                    else:
                        release_visa_resource_manager(manager)
            return True

    def _exchange(self, function: int, register: int, value: int, data: bytes = b"", *, probing: bool = False) -> bytes:
        request = rtu_frame(bytes([self.address, function])
                            + register.to_bytes(2, "big") + value.to_bytes(2, "big") + data)
        with self._lock:
            if self._instrument is None:
                raise RuntimeError(f"{self.label} 电源未连接")
            port = self._instrument
            # 3.5 silent 8N1 character times between complete transactions.
            delay = max(0.004, 35 / self.baud_rate) - (time.monotonic() - self._last_exchange)
            if delay > 0:
                time.sleep(delay)
            response = b""
            try:
                from pyvisa.constants import BufferOperation
                port.flush(BufferOperation.discard_read_buffer)
                port.write_raw(request)
                header = bytes(port.read_bytes(2))
                response = header
                if len(header) != 2 or header[0] != self.address:
                    raise RuntimeError(f"{self.label} 响应地址或长度不匹配")
                expected = 1 if function == 1 else value * 2
                if header[1] == function | 0x80:
                    response = header + bytes(port.read_bytes(3))
                elif header[1] != function:
                    raise RuntimeError(f"{self.label} 响应功能码不匹配")
                elif function in (5, 6, 16):
                    response = header + bytes(port.read_bytes(6))
                else:
                    count = bytes(port.read_bytes(1))
                    if count != bytes([expected]):
                        raise RuntimeError(f"{self.label} 响应字节数不匹配")
                    response = header + count + bytes(port.read_bytes(expected + 2))
                expected_size = 5 if response[1] & 0x80 else (8 if function in (5, 6, 16) else 5 + expected)
                if len(response) != expected_size or rtu_frame(response[:-2]) != response:
                    raise RuntimeError(f"{self.label} 响应 CRC 或长度校验失败")
                if response[1] & 0x80:
                    raise RuntimeError(f"{self.label} Modbus 异常响应：0x{response[2]:02X}")
                if function in (5, 6, 16) and response != rtu_frame(request[:6]):
                    raise RuntimeError(f"{self.label} 未确认写入：响应回显不匹配")
                if function in (1, 5, 6, 16):
                    _LOGGER.debug(f"{self.label} RTU | resource=%s | tx=%s | rx=%s",
                                  self.resource, request.hex(" "), response.hex(" "))
                return response[2:-2]
            except Exception as exc:
                # Most addresses on a multidrop bus are empty, not device faults.
                if probing and not response and "VI_ERROR_TMO" in str(exc):
                    raise
                _LOGGER.exception(f"{self.label} RTU 失败 | resource=%s | tx=%s | rx=%s",
                                  self.resource, request.hex(" "), response.hex(" "))
                raise
            finally:
                self._last_exchange = time.monotonic()
