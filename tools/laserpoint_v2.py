"""LaserPoint PcPlug USB B2/Ub07 thermopile (K05) binary power stream."""

from __future__ import annotations

import math
import re
import time

from combined_test.runtime_logging import get_runtime_logger

# EEPROM command suffixes name slots, not necessarily the stored wavelengths.
# E.g. L925 can actually hold 940 nm. Only A through N allow interpolation.
_SLOTS = (
    ("200", "200"), ("266", "266"), ("355", "355"), ("532", "532"),
    ("625", "625"), ("700", "700"), ("835", "835"), ("925", "925"),
    ("1064", "LYAG"), ("1310", "IR1"), ("1480", "IR2"), ("1550", "IR3"),
    ("1625", "IR4"), ("2100", "HLY"), ("2940", "ERY"), ("10600", "LCO2"),
)
_FRAME_SIZE = 17
_FRAME = re.compile(rb"#A([+ -])(.{2})([+ -])(.{2})t(\d{3})Y(\d{3});", re.DOTALL)
# B2 thermopile ADC transfer, in mV per signed x1 count. The second channel
# has 10 times the analog gain and is transmitted in the same frame.
_MV_PER_COUNT = 4.0 / 3145.68


def _parameter(port, command: str, tag: str) -> float:
    raw = port.query(command).strip().removesuffix(";")
    number = raw.removeprefix("#" + tag)
    if number == raw or not re.fullmatch(r"\d+(?:\.\d+)?", number):
        raise RuntimeError(f"LaserPoint V2 校准参数无效：{command} -> {raw!r}")
    result = float(number)
    if not math.isfinite(result):
        raise RuntimeError(f"LaserPoint V2 校准参数超出范围：{command}")
    return result


def _spectral_factor(port, nm: int) -> float:
    previous = None
    for index, (slot, factor_slot) in enumerate(_SLOTS):
        tag = chr(ord("A") + index)
        wavelength = _parameter(port, "*L" + slot, "L" + tag)
        factor = _parameter(port, "*CF" + factor_slot, "C" + tag)
        if not wavelength or not factor:
            previous = None
            continue
        if wavelength == nm:
            return factor
        if previous and index < 14:
            left, low = previous
            if left < nm < wavelength:
                return low + (factor - low) * (nm - left) / (wavelength - left)
        previous = wavelength, factor
    raise RuntimeError(f"LaserPoint V2 没有覆盖 {nm} nm 的有效校准数据")


class PcPlugV2:
    def __init__(self, port):
        self.port = port
        self.streaming = False
        self.factor = None
        self.gain_mode = 3
        self.token = ""

    def configure(self, wavelength_nm: int) -> None:
        if self.streaming:
            raise RuntimeError("请先停止 LaserPoint V2 采集")
        self.factor = None
        if self.port.query("*KEFUN").strip().removesuffix(";") != "#K05":
            raise RuntimeError("LaserPoint V2 仅支持 K05 热电功率探头")
        sensitivity = _parameter(self.port, "*WSENS", "W")
        self.full_scale = _parameter(self.port, "*FSSCH", "f")
        self.temp_factor = _parameter(self.port, "*COTEB", "Q")
        if min(sensitivity, self.full_scale, self.temp_factor) <= 0:
            raise RuntimeError("LaserPoint V2 灵敏度、量程或温度系数无效")
        self.factor = _spectral_factor(self.port, wavelength_nm) / sensitivity
        # The reader announces readiness immediately after setup. Validate one
        # frame here, and never replay it as the first timed measurement.
        for attempt in range(2):
            self.streaming = True  # A lost acknowledgement still requires *COMMAND.
            self.port.write("*DATA")
            ack = self.port.read_bytes(6)
            if ack == b"#DATA;":
                self._decode(self.port.read_bytes(_FRAME_SIZE))
                return
            self.stop()  # Only a confirmed return to command mode permits a retry.
            if attempt or b"??" in ack:
                raise RuntimeError(f"LaserPoint V2 未确认启动数据流：{ack!r}")
            get_runtime_logger("devices").warning("LaserPoint V2 启动回复异常，重启数据流：%r", ack)

    def _decode(self, frame: bytes) -> float:
        match = _FRAME.fullmatch(frame)
        if not match:
            raise RuntimeError("LaserPoint V2 功率数据帧无效")
        sign1, data1, sign10, data10, temperature, status = match.groups()
        flags = int(status)
        if not flags & 1 or flags & 8 or flags & 0xC0:
            raise RuntimeError(f"LaserPoint V2 探头连接、冷却或量程报警，状态 {flags:03d}")
        if not flags & 2 and self.temp_factor != 1:
            raise RuntimeError("LaserPoint V2 缺少温度反馈，无法修正功率")
        correction = self.temp_factor + (1 - self.temp_factor) * (int(temperature) / 200)
        if correction <= 0:
            raise RuntimeError("LaserPoint V2 温度修正无效")
        scale = _MV_PER_COUNT * self.factor * correction
        wide = int.from_bytes(data1, "big") * (-1 if sign1 == b"-" else 1) * scale
        fine = int.from_bytes(data10, "big") * (-1 if sign10 == b"-" else 1) * scale / 10
        # Auto selects the more sensitive channel only within its usable range.
        use_fine = self.gain_mode == 1 or (
            self.gain_mode == 3 and max(abs(wide), abs(fine)) < self.full_scale / 10
        )
        watts = fine if use_fine else wide
        limit = self.full_scale / 10 if use_fine else self.full_scale
        if not math.isfinite(watts) or abs(watts) > limit:
            raise RuntimeError("LaserPoint V2 功率超出当前量程")
        self.step_w = scale / (10 if use_fine else 1)
        self.token = f"laserpoint:{int(use_fine)}:{limit:.17g}:1"
        return watts

    def read_power_w(self) -> float:
        if self.factor is None or not self.streaming:
            raise RuntimeError("LaserPoint V2 数据流未就绪")
        # ADC bytes may include ';'. Consume whole frames, including any
        # partial one already in flight, then wait for a fresh measurement.
        buffered = self.port.bytes_in_buffer
        frames = (buffered + _FRAME_SIZE - 1) // _FRAME_SIZE + 1
        packet = self.port.read_bytes(frames * _FRAME_SIZE)
        if len(packet) != frames * _FRAME_SIZE:
            raise RuntimeError("LaserPoint V2 数据帧不完整")
        for offset in range(0, len(packet), _FRAME_SIZE):
            watts = self._decode(packet[offset:offset + _FRAME_SIZE])
        return watts

    def stop(self) -> None:
        if not self.streaming:
            return
        self.port.write("*COMMAND")
        deadline = time.monotonic() + 0.5
        tail = b""
        while time.monotonic() < deadline:
            size = self.port.bytes_in_buffer
            if size:
                tail = (tail + self.port.read_bytes(size))[-9:]
                if tail == b"#COMMAND;":
                    self.streaming = False
                    return
            time.sleep(0.005)
        get_runtime_logger("devices").error("LaserPoint V2 未确认停止数据流")
        raise RuntimeError("LaserPoint V2 未确认停止数据流")
