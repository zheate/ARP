"""Probe-bound, runtime-only software zero; never changes the device zero."""

import math
from typing import Any

from .station_support import normalize_device_serial


class PowerMeterRelativeZero:
    def __init__(self, station: Any) -> None:
        self.station = station
        self._offsets: dict[tuple[str, float], float] = {}

    def _key(self) -> tuple[str, float]:
        config = self.station.configuration
        return (
            normalize_device_serial(config.get("powerMeterSerialNumber", "")),
            float(config["powerMeterWavelengthNm"]),
        )

    def snapshot(self) -> dict[str, Any]:
        serial, wavelength = self._key()
        offset = self._offsets.get((serial, wavelength))
        enabled = (
            self.station.configuration.get("powerMeterDriverKind") == "laserpoint"
            and offset is not None
        )
        return {
            "mode": "software", "enabled": enabled,
            "offsetW": offset if enabled else 0.0,
            "serialNumber": serial, "wavelengthNm": wavelength,
        }

    def set_enabled(self, enabled: bool) -> None:
        # The caller holds the station lock, excluding acquisition/configuration.
        st = self.station
        if st.record_store.unsaved_records():
            raise ValueError("请先保存已有测试点，再切换相对调零")
        if st.power_stability.job:
            raise ValueError("请先结束功率计噪声学习，再切换相对调零")
        key = self._key()
        if not enabled:
            self._offsets.pop(key, None)
            st.notify("info", "相对调零", "LaserPoint 软件相对调零已取消，已恢复设备读数")
            return
        if not key[0]:
            raise ValueError("请先识别功率计，确认探头 SN 后再进行相对调零")

        from tools.power_meter_mvp import LaserPointPowerMeter

        meter = LaserPointPowerMeter(str(st.configuration["powerMeterResource"]))
        try:
            if meter.test() != "OK":
                raise RuntimeError("功率计自检未返回 OK")
            if normalize_device_serial(meter.probe_serial_number) != key[0]:
                raise RuntimeError("功率计探头 SN 与已选择的探头不一致，请重新识别功率计")
            # Match acquisition settings; read_power_w returns unadjusted watts.
            meter.set_power_mode()
            meter.set_gain_mode(3)
            meter.set_wavelength(key[1])
            offset_w = meter.read_power_w()
            if not math.isfinite(offset_w):
                raise RuntimeError("功率计返回无效基线，未更改相对调零")
        finally:
            meter.close()
        self._offsets[key] = offset_w
        st.notify("info", "相对调零", f"LaserPoint 软件相对调零已启用，基线 {offset_w:g} W；重启后清除")
