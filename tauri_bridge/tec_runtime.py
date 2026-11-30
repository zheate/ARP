"""Own the TEC serial session and publish readbacks independently of acquisition."""

from contextlib import ExitStack
from dataclasses import dataclass, replace
import threading
from typing import Any, Callable

from combined_test.tec_controller import (
    MAX_TEMPERATURE_C, MIN_TEMPERATURE_C, TEC_CHANNELS, TecController, list_tec_serial_resources,
)

from .command_safety import finite_number


@dataclass(frozen=True)
class TecChannel:
    channel: int
    measured_c: float
    target_c: float
    enabled: bool
    alarm: int

    def snapshot(self) -> dict[str, Any]:
        return {
            "channel": self.channel, "measuredC": self.measured_c, "targetC": self.target_c,
            "enabled": self.enabled, "alarm": self.alarm,
        }


class TecRuntime:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._session: ExitStack | None = None
        self._controller: TecController | None = None
        self._poll_stop: threading.Event | None = None
        self._resources: tuple[str, ...] | None = None
        self._resource = ""
        self._channels: tuple[TecChannel, ...] = ()
        self._snapshot: dict[str, Any] = {}
        self._publish()

    def snapshot(self) -> dict[str, Any]:
        # Snapshot streams never take the serial I/O lock.
        return self._snapshot

    def _publish(self, error: str = "") -> None:
        self._snapshot = {
            "resources": self._resources,
            "resource": self._resource,
            "connected": self._controller is not None,
            "error": error,
            "channels": [channel.snapshot() for channel in self._channels],
            "testTemperatureC": self._test_temperature(),
        }

    def _test_temperature(self) -> str | None:
        if self._controller is not None and not self._channels:
            return "TEC温度未确认"
        enabled = [channel for channel in self._channels if channel.enabled]
        if not enabled:
            return None
        if len({channel.target_c for channel in enabled}) == 1:
            return f"TEC{enabled[0].target_c:g}°C"
        return "TEC " + " / ".join(
            f"{channel.channel}路{channel.target_c:g}°C" for channel in enabled
        )

    def command(self, action: str, params: dict[str, Any], check_command: Callable[[], None]) -> None:
        with self._lock:
            if action == "refresh":
                self._resources = tuple(list_tec_serial_resources())
                self._publish(self._snapshot["error"])
                return
            if action == "connect":
                self._connect(params.get("resource"), check_command)
                return
            if self._controller is None:
                raise RuntimeError("请先连接 TEC 温控仪")
            if action == "disconnect":
                if any(self._controller.read_enabled(channel) for channel in TEC_CHANNELS):
                    raise RuntimeError("请先关闭两个通道的控温，再断开 TEC")
                self._disconnect()
                return

            channel = params.get("channel")
            if type(channel) is not int or channel not in TEC_CHANNELS:
                raise ValueError("TEC 通道必须为 1 或 2")
            try:
                if action == "setTemperature":
                    target = finite_number(params.get("targetC"), "TEC 目标温度",
                                           minimum=MIN_TEMPERATURE_C, maximum=MAX_TEMPERATURE_C)
                    self._controller.set_temperature(channel, target, check_command)
                    self._update_channel(channel, target_c=target)
                elif action == "setEnabled":
                    enabled = params.get("enabled")
                    if type(enabled) is not bool:
                        raise ValueError("TEC 控温状态必须为布尔值")
                    if enabled:
                        if self._controller.read_alarms()[channel - 1] != 0:
                            raise ValueError(f"TEC 通道 {channel} 有报警，无法开启控温")
                        check_command()
                    self._controller.set_enabled(channel, enabled)
                    self._update_channel(channel, enabled=enabled)
                else:
                    raise KeyError(action)
            except (ValueError, KeyError):
                raise
            except Exception as exc:
                self._channels = ()
                self._publish(str(exc))
                raise

    def _update_channel(self, channel: int, **changes: Any) -> None:
        self._channels = tuple(
            replace(item, **changes) if item.channel == channel else item for item in self._channels
        )
        self._publish(self._snapshot["error"])

    @staticmethod
    def _read_channels(controller: TecController) -> tuple[TecChannel, ...]:
        alarms = controller.read_alarms()
        return tuple(
            TecChannel(channel, controller.read_temperature(0xB0, channel),
                       controller.read_temperature(0xB1, channel),
                       controller.read_enabled(channel), alarms[channel - 1])
            for channel in TEC_CHANNELS
        )

    def _connect(self, resource: Any, check_command: Callable[[], None]) -> None:
        if self._controller is not None:
            raise RuntimeError("TEC 已连接")
        if not isinstance(resource, str) or resource not in (self._resources or ()):
            raise ValueError("请识别并选择 TEC 串口")
        check_command()
        with ExitStack() as session:
            controller = session.enter_context(TecController.open(resource))
            channels = self._read_channels(controller)
            check_command()
            self._session = session.pop_all()
        self._controller = controller
        self._resource = resource
        self._channels = channels
        self._publish()
        stop = self._poll_stop = threading.Event()
        threading.Thread(target=self._poll, args=(stop,), name="tec-readback", daemon=True).start()

    def _poll(self, stop: threading.Event) -> None:
        while not stop.wait(1.0):
            # Don't queue a poll behind an operator command or a safe stop.
            if not self._lock.acquire(blocking=False):
                continue
            try:
                if stop.is_set() or self._controller is None:
                    return
                self._channels = self._read_channels(self._controller)
                self._publish()
            except Exception as exc:
                self._channels = ()
                self._publish(str(exc))
            finally:
                self._lock.release()

    def _disconnect(self) -> None:
        if self._poll_stop is not None:
            self._poll_stop.set()
        session = self._session
        self._controller = self._session = self._poll_stop = None
        self._channels = ()
        self._publish()
        if session is not None:
            session.close()

    def stop(self, *, disconnect: bool = False) -> None:
        with self._lock:
            if self._controller is None:
                return
            errors = []
            for channel in TEC_CHANNELS:
                try:
                    self._controller.set_enabled(channel, False)
                    self._update_channel(channel, enabled=False)
                except Exception as exc:
                    errors.append(f"通道 {channel}：{exc}")
            if errors:
                self._channels = ()
                detail = "TEC 控温关闭未确认：" + "；".join(errors)
                self._publish(detail)
                raise RuntimeError(detail)
            if disconnect:
                self._disconnect()
