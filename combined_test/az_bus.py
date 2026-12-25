"""One VISA handle per AZ bus, shared by the main station and aging workers."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from .modbus_rtu import RtuSerial

AZ_SWITCH_INTERVAL_S = 0.100
AZ_TURN_TIMEOUT_S = 4.0


class _Bus:
    def __init__(self, resource, factory):
        self._turn = threading.Condition()
        self._active = False
        self._waiting_controls = 0
        self.transport = RtuSerial(resource, 9600, 1, 600, factory)
        self.transport.label = "格平 AZ3000-250"
        self.clients = set()
        self.last_address = None
        self.finished = 0.0

    @contextmanager
    def turn(self, *, scan=False):
        # A scan of absent addresses must not keep reacquiring the port ahead
        # of a station waiting to control or shut down a connected supply.
        with self._turn:
            if not scan:
                self._waiting_controls += 1
            try:
                if not self._turn.wait_for(lambda: not self._active and not (scan and self._waiting_controls),
                                           timeout=AZ_TURN_TIMEOUT_S):
                    raise TimeoutError("格平共享串口等待超时，未发送指令")
                self._active = True
            finally:
                if not scan:
                    self._waiting_controls -= 1
        try:
            yield
        finally:
            with self._turn:
                self._active = False
                self._turn.notify_all()


class AzBusPool:
    """Keep the last transaction time even across disconnect/reconnect."""

    def __init__(self, factory=None):
        self._factory = factory
        self._lock = threading.Lock()
        self._ports = {}

    def open(self, resource, baud, address, timeout):
        key = resource.strip().upper()
        with self._lock:
            if key not in self._ports:
                self._ports[key] = _Bus(key, self._factory)
            bus = self._ports[key]
        return AzSession(bus, baud, address, timeout)


class AzSession:
    """An address lease. Discovery uses a read-only lease with no fixed address."""

    def __init__(self, bus, baud, address, timeout):
        self.bus = bus
        self.address = address
        self.timeout = timeout
        with bus.turn(scan=address is None):
            port = bus.transport
            if bus.clients:
                if port.baud_rate != baud:
                    raise ValueError("同一格平串口必须使用相同波特率")
                if address is not None and any(c.address == address for c in bus.clients):
                    raise ValueError(f"格平地址 {address:X} 已由其他工位占用")
            else:
                port.baud_rate, port.timeout_ms = baud, timeout
                try:
                    port._open()
                except Exception:
                    port.disconnect_device()
                    raise
            bus.clients.add(self)

    def close(self):
        with self.bus.turn():
            if self in self.bus.clients:
                self.bus.clients.remove(self)
                if not self.bus.clients:
                    self.bus.transport.disconnect_device()

    @contextmanager
    def transaction(self, address):
        # Keep preflight, safety check, write and verification on the same unit.
        bus = self.bus
        with bus.turn(scan=self.address is None):
            if self not in bus.clients or type(address) is not int or not 1 <= address <= 15:
                raise RuntimeError("格平会话或地址无效")
            if self.address is not None and address != self.address:
                raise RuntimeError("格平连接地址不符")
            if self.address is None and any(c.address == address for c in bus.clients):
                raise RuntimeError(f"地址 {address:X} 已占用")
            if bus.last_address is not None and bus.last_address != address:
                # Some Windows Python builds use a 15.625 ms tick for monotonic().
                deadline = bus.finished + AZ_SWITCH_INTERVAL_S
                while (delay := deadline - time.perf_counter()) > 0:
                    time.sleep(delay)
            port = bus.transport
            port.address = address
            if port.timeout_ms != self.timeout:
                port._instrument.timeout = self.timeout
                port.timeout_ms = self.timeout
            try:
                yield self._exchange
            finally:
                bus.last_address = address
                bus.finished = time.perf_counter()

    def _exchange(self, function, register, count, data=b""):
        if self.address is None and function != 3:
            raise RuntimeError("格平识别只允许读取寄存器")
        return self.bus.transport._exchange(function, register, count, data, probing=self.address is None)
