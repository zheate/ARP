"""Four isolated aging processes and the shared physical-device interlock."""
from __future__ import annotations

import copy
import json
import multiprocessing
import queue
import threading
import time
from concurrent.futures import Future, TimeoutError
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from uuid import uuid4

from combined_test.devices import extract_power_resource_name, normalize_power_resource_name
from .aging_worker import ACTIONS, serve
from .az_bus_worker import serve_az_bus
from .device_aliases import resource_field

COUNT = 4
ACQUIRE = {"powerMeter.setRelativeZero", "powerSupply.connect", "powerMeter.start", "automatic.start", "tec.connect"}


@dataclass(frozen=True)
class AzEndpoint:
    port: str
    baud: int
    address: int


def physical_port(key):
    return key.port if isinstance(key, AzEndpoint) else key


def device_keys(config, supply, meter, sn=False):
    keys = set()
    if supply:
        kind = config["powerSupplyKind"]
        resource = normalize_power_resource_name(config[resource_field(kind)])
        if resource:
            keys.add(AzEndpoint(resource, config["azBaudRate"], config["azAddress"])
                     if kind == "az" else resource)
    if meter:
        resource = normalize_power_resource_name(extract_power_resource_name(config["powerMeterResource"]))
        if resource:
            if resource in map(physical_port, keys):
                raise ValueError("电源与功率计不能使用同一端口")
            keys.add(resource)
        serial = str(config["powerMeterSerialNumber"]).strip().upper()
        if serial:
            keys.add(f'probe:{config["powerMeterDriverKind"]}:{serial}')
    if sn and str(config["sn"]).strip():
        keys.add("SN:" + str(config["sn"]).strip().upper())
    return keys


def occupied(snap, action=""):
    if not snap:
        return set()
    devices = snap["devices"]
    supply = devices["powerSupply"]["connected"] or action == "powerSupply.connect"
    meter = devices["powerMeter"]["running"] or action in {"powerMeter.start", "powerMeter.setRelativeZero", "automatic.start"}
    running = snap["automaticTest"]["state"] not in {"idle", "completed"} or action == "automatic.start"
    return device_keys(snap["configuration"], supply, meter, running)


class Lane:
    def __init__(self, number, backend, lock):
        self.number = number
        self.lock = lock
        self.state = None
        self.process = None
        self.updated = time.monotonic()
        self.error = ""
        self.pending = {}
        self.energizing = None
        self.outbound = queue.SimpleQueue()
        self.stop_future = None
        self.notify = backend.notify
        self.last_alarm = ""
        self.last_protection_id = None
        self.protected_session = None
        self.reserved = set()
        self.scanning = False
        self.closing = False
        self.thread = threading.Thread(target=self._run, args=(backend, serve), daemon=True,
                                       name=f"aging-state-{number}")

    def start(self):
        if self.closing:
            return
        try:
            self.thread.start()
        except Exception as exc:
            self.lost(exc)

    def _run(self, backend, worker):
        # The reader owns startup too. No process creation, filesystem access or
        # pipe writes run on the request thread or under the interlock.
        process = None
        try:
            root = backend.settings.path.parent
            defaults = {}
            if not (root / f"aging-{self.number}" / "settings.json").exists():
                # Existing workers load their own profiles. Sending the full
                # library through the Windows spawn pipe can block until read.
                with backend.runtime._lock:
                    defaults["profiles"] = copy.deepcopy(backend.device_profiles)
                    defaults["outputDir"] = backend.configuration["outputDir"]
            if self.closing:
                return
            context = multiprocessing.get_context("spawn")
            with ExitStack() as pipes:
                self.pipe, child = context.Pipe()
                pipes.callback(self.pipe.close)
                pipes.callback(child.close)
                bus, worker_bus = context.Pipe()
                pipes.callback(bus.close)
                pipes.callback(worker_bus.close)
                defaults["az_bus"] = worker_bus
                process = context.Process(target=worker, name=f"aging-{self.number}",
                                          args=(child, root, self.number, defaults))
                process.start()
                self.process = process
                child.close()
                worker_bus.close()
                if self.closing:
                    self.pipe.send((None, "exit", {}, None))
                    return
                threading.Thread(target=serve_az_bus, args=(bus, backend.az_bus), daemon=True,
                                 name=f"aging-az-{self.number}").start()
                # The bus server now owns its endpoint. Only the state reader
                # closes the command pipe, including on a writer start failure.
                pipes.pop_all()
            with self.pipe:
                threading.Thread(target=self.write, daemon=True, name=f"aging-commands-{self.number}").start()
                self.read()
        except Exception as exc:
            self.lost(exc)
        finally:
            self.outbound.put(None)
            if process is not None and process.pid is not None:
                process.join(timeout=5)

    def write(self):
        # A hung driver must not make a pipe write block the cross-station lock.
        try:
            while True:
                packet = self.outbound.get()
                if packet is None:
                    return
                self.pipe.send(packet)
                if packet[1] == "exit":
                    return
        except OSError:
            self.lost()

    def lost(self, exc=None):
        with self.lock:
            if self.closing or self.error:
                return
            if self.state is None:
                self.error = "工位启动失败，请重新进入老化测试" + (f"（{exc}）" if exc else "")
            else:
                self.error = "进程中断，输出状态未知，请立即检查实体电源"
            for future in self.pending.values():
                future.set_exception(RuntimeError(self.error))
            self.pending.clear()
        self.report_fault()

    def _relay_power_protection(self, state):
        # Worker snapshots repeat the last notices across commands and sessions.
        # Each lane owns one worker. The parent allocates its own global notice ID.
        for notice in reversed(state["backend"]["notices"]):
            if notice.get("code") != "power_protection":
                continue
            if notice["id"] != self.last_protection_id:
                self.last_protection_id = notice["id"]
                self.protected_session = state["automaticTest"]["sessionId"]
                label = f"老化工位 {self.number:02d}"
                self.notify("error", f"{label} · 功率保护", f"{label}\n{notice['message']}",
                            code="power_protection")
            break

    def report_fault(self):
        alarm = self.fault()
        if self.state and not alarm:
            auto = self.state["automaticTest"]
            shutdown = self.state["safety"]["shutdown"]
            if shutdown["requested"] and not shutdown["confirmed"]:
                alarm = shutdown["reason"] or "下电未确认"
            elif auto["terminalOutcome"] == "shutdown_unconfirmed" or (
                auto["terminalOutcome"] == "aborted_shutdown_confirmed"
                and not (self.protected_session and self.protected_session == auto["sessionId"])
            ):
                alarm = auto["terminalReason"]
            elif auto["exportStatus"] == "failed":
                alarm = auto["exportError"]
        if alarm and alarm != self.last_alarm:
            self.notify("error", f"老化工位 {self.number:02d}", alarm)
        self.last_alarm = alarm

    def read(self):
        try:
            while True:
                if not self.pipe.poll(1):
                    self.report_fault()
                    continue
                key, error, state = self.pipe.recv()
                with self.lock:
                    self.state = state
                    self.updated = time.monotonic()
                    if key in self.pending:
                        future = self.pending.pop(key)
                        if key == self.energizing:
                            self.energizing = None
                        if not self.pending:
                            self.reserved.clear()
                            self.scanning = False
                        if error:
                            future.set_exception(RuntimeError(error))
                        else:
                            future.set_result(state)
                self._relay_power_protection(state)
                self.report_fault()
        except (OSError, EOFError):
            self.lost()

    def restartable(self):
        return bool(self.error and self.state and self.process is not None
                    and not self.thread.is_alive() and self.process.exitcode is not None)

    def fault(self):
        if self.state is None:
            return self.error
        return self.error or ("通信超时，输出状态未知，请核查电源" if time.monotonic() - self.updated > 8 else "")

    def detecting(self):
        return self.scanning or (self.state and any(
            self.state["devices"][key]["detecting"] for key in ("powerSupply", "powerMeter")
        ))

    def send(self, action, args, generation):
        if self.error:
            raise RuntimeError(self.error)
        if action == "stop" and self.stop_future and not self.stop_future.done():
            return self.stop_future
        key = uuid4().hex
        future = Future()
        self.pending[key] = future
        if action == "automatic.start" or (action == "powerSupply.setOutput" and args.get("enabled")):
            self.energizing = key
        if action == "stop":
            self.stop_future = future
        self.outbound.put((key, action, args, generation))
        return future


class AgingManager:
    def __init__(self, backend):
        self.backend = backend
        self.lock = threading.RLock()
        self.lanes = {}
        self.main_pending = set()
        self.main_scan = False
        self.stopping = 0
        self.closed = False
        self.unconfirmed = {}

    def check_previous_outputs(self):
        for n in range(1, COUNT + 1):
            marker = self.backend.settings.path.parent / f"aging-{n}" / "output-uncertain.json"
            if marker.exists():
                try:
                    self.unconfirmed[n] = device_keys(json.loads(marker.read_text(encoding="utf8")), True, False, True)
                except Exception:
                    self.unconfirmed[n] = None
                self.backend.notify("error", f"老化工位 {n:02d}", "上次输出状态未知，请进入老化测试核查实体电源")

    def restart(self, n, runtime_id):
        with self.lock:
            if type(n) is not int:
                raise ValueError("无效的工位编号")
            lane = self.lanes.get(n)
            if (self.closed or self.stopping or not lane or not lane.restartable()
                    or runtime_id != lane.state["backend"]["runtimeId"]):
                raise RuntimeError("工位进程尚未退出或状态已变更")
            self.unconfirmed[n] = occupied(lane.state) | lane.reserved
            replacement = self.lanes[n] = Lane(n, self.backend, self.lock)
        replacement.start()
        return self.overview()

    def window_locked(self):
        """Check every station, including pending starts and unresolved output after a restart."""
        with self.lock:
            for number in self.unconfirmed:
                lane = self.lanes.get(number)
                if not lane or not lane.state or lane.state.get("recovery", {}).get("locked") is not False:
                    return True
            for lane in self.lanes.values():
                if lane.energizing:
                    return True
                state = lane.state
                if not state:
                    continue
                phase = state["automaticTest"]["state"]
                shutdown = state["safety"]["shutdown"]
                supply = state["devices"]["powerSupply"]
                if (phase not in ("idle", "completed") or state.get("recovery", {}).get("locked")
                        or supply["outputEnabled"] is True
                        or (supply["connected"] and supply["outputEnabled"] is None
                            and state["configuration"]["powerSupplyKind"] != "ch341")
                        or ((phase == "completed" or shutdown["requested"]) and not shutdown["confirmed"])):
                    return True
            return False

    @contextmanager
    def window_close(self):
        # Check and reserve under the command lock. Workers must still be able
        # to publish snapshots while the ordinary shutdown path waits for them.
        with self.lock:
            allowed = not self.window_locked()
            if allowed:
                self.stopping += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self.lock:
                    self.stopping -= 1

    def overview(self, *, initialize=False):
        launching = []
        with self.lock:
            if initialize and not self.stopping and not self.closed:
                for n in range(1, COUNT + 1):
                    lane = self.lanes.get(n)
                    # Reserve the slot before releasing the lock. Never replace
                    # a once-ready worker whose output could now be unknown.
                    if lane is None or (lane.state is None and lane.error):
                        lane = self.lanes[n] = Lane(n, self.backend, self.lock)
                        launching.append(lane)
            result = {"lanes": [
                {"number": lane.number, "snapshot": lane.state, "fault": lane.fault(),
                 "pending": bool(lane.pending), "restartable": lane.restartable()} for lane in self.lanes.values()
            ]}
        for lane in launching:
            lane.start()
        return result

    def _check(self, n, keys, scan_config=None):
        others = set()
        for number, previous in tuple(self.unconfirmed.items()):
            previous_lane = self.lanes.get(number)
            if (previous_lane and previous_lane.state
                    and previous_lane.state.get("recovery", {}).get("locked") is False):
                del self.unconfirmed[number]
                continue
            if previous is None:
                raise ValueError(f"工位 {number} 上次输出身份未知，请核查实体电源")
            others.update(previous)
        scanning = False
        if n:
            b = self.backend
            st = b.runtime
            others.update(self.main_pending)
            others.update(device_keys(st.configuration, st.power_supply_controller is not None,
                                      st.power_meter_reader is not None, not st.manual_controls_allowed()))
            tec = b.tec.snapshot()
            if tec["connected"]:
                others.add(normalize_power_resource_name(tec["resource"]))
            scanning = self.main_scan or b.power_meter_detect_thread or b.power_supply_detect_thread
        for i, lane in self.lanes.items():
            if n == i:
                continue
            others.update(lane.reserved)
            others.update(occupied(lane.state))
            scanning = scanning or (not lane.restartable() and lane.detecting())
        for key in keys:
            for other in others:
                if physical_port(key) != physical_port(other):
                    continue
                if isinstance(key, AzEndpoint) and isinstance(other, AzEndpoint):
                    if key.baud != other.baud:
                        raise ValueError("同一格平串口必须使用相同波特率")
                    if key.address != other.address:
                        continue
                raise ValueError("设备端口、地址、探头或产品 SN 已被其他工位或测试页面占用")
        if scanning:
            raise ValueError("其他工位正在识别设备，请等待识别结束")
        # Only AZ discovery can probe free addresses on an already open bus.
        shared = scan_config and scan_config["powerSupplyKind"] == "az"
        return tuple(physical_port(key) for key in others
                     if physical_port(key).startswith(("ASRL", "OPHIR::USB::"))
                     and not (shared and isinstance(key, AzEndpoint) and key.baud == scan_config["azBaudRate"]))

    @contextmanager
    def main_access(self, action, params):
        scan = action == "device.refresh" and params.get("device", "all") in {"powerSupply", "powerMeter", "all"}
        if not scan and action not in ACQUIRE:
            yield
            return
        with self.lock:
            config = {**self.backend.configuration, **params} if action == "automatic.start" else self.backend.configuration
            keys = device_keys(config, action == "powerSupply.connect",
                               action in {"powerMeter.start", "powerMeter.setRelativeZero", "automatic.start"}, action == "automatic.start")
            if action == "tec.connect":
                keys.add(normalize_power_resource_name(params["resource"]))
            if self.lanes or self.unconfirmed:
                scan_config = config if scan and params.get("device") == "powerSupply" else None
                self.backend.reserved_resources = self._check(0, keys, scan_config)
            self.main_pending = keys
            self.main_scan = scan
        try:
            yield
        finally:
            with self.lock:
                self.main_pending = set()
                self.main_scan = False
                self.backend.reserved_resources = ()

    def dispatch(self, method, params):
        if method == "aging.open" and "restart" in params:
            return self.restart(params["restart"], params.get("runtimeId"))
        if method in {"aging.open", "aging.overview"}:
            return self.overview(initialize=method == "aging.open")
        if method not in {"aging.command", "aging.stop"}:
            raise ValueError("未知老化指令")
        n = params.get("lane")
        action = "stop" if method == "aging.stop" else params.get("action")
        args = params.get("args", {})
        with self.lock:
            if self.closed or type(n) is not int or n not in self.lanes or not isinstance(args, dict):
                raise ValueError("老化工位未就绪")
            lane = self.lanes[n]
            if lane.state is None:
                raise ValueError(lane.error or "老化工位未就绪")
            if method != "aging.stop":
                if action not in ACTIONS or lane.pending or self.stopping:
                    raise ValueError("工位未就绪或有操作正在执行")
                if lane.fault():
                    raise RuntimeError(lane.fault())
                if lane.state.get("recovery", {}).get("locked") and not action.startswith("recovery."):
                    raise RuntimeError("上次输出状态未知，请先核查实体电源")
                if lane.detecting():
                    raise ValueError("请等待设备识别完成")
                if params.get("runtimeId") != lane.state["backend"]["runtimeId"] or params.get("generation") != lane.state["generation"]:
                    raise ValueError("工位状态已更新，请重新确认")
                if action in ACQUIRE or action == "device.refresh":
                    keys = occupied(lane.state, action)
                    scan = action == "device.refresh"
                    scan_config = lane.state["configuration"] if scan and args.get("device") == "powerSupply" else None
                    args = {**args, "_reserved": self._check(n, keys, scan_config)}
                    lane.reserved = keys
                    lane.scanning = scan
            future = lane.send(action, args if action != "stop" else {}, params.get("generation"))
        try:
            return future.result(timeout=48)
        except TimeoutError:
            raise RuntimeError(f"工位 {n} 操作超时，执行结果未知，请核查设备") from None

    @contextmanager
    def stop_all(self):
        # Fan out before waiting for ANY station, including the legacy runtime.
        pending, errors = [], []
        with self.lock:
            self.stopping += 1
            for n in self.unconfirmed:
                if n not in self.lanes or self.lanes[n].state is None:
                    errors.append(f"老化工位 {n} 上次输出状态未知")
            for n, lane in self.lanes.items():
                # Until the first snapshot no hardware command can be accepted.
                # A previously ready worker always retains its last snapshot.
                if lane.state is None:
                    continue
                try:
                    pending.append((n, lane.send("stop", {}, None)))
                except Exception as exc:
                    errors.append(f"老化工位 {n}：{exc}")
        try:
            yield
        finally:
            deadline = time.monotonic() + 45
            for n, future in pending:
                try:
                    state = future.result(timeout=max(0, deadline - time.monotonic()))
                    shutdown = state["safety"]["shutdown"]
                    if (state["devices"]["powerSupply"]["connected"] or shutdown["requested"]) and not shutdown["confirmed"]:
                        errors.append(f"老化工位 {n} 下电未确认")
                except Exception as exc:
                    errors.append(f"老化工位 {n} 下电未确认：{exc or '超时'}")
            with self.lock:
                self.stopping -= 1
            if errors:
                raise RuntimeError("；".join(errors))

    def close(self):
        with self.lock:
            self.closed = True
            lanes = list(self.lanes.values())
            for lane in lanes:
                lane.closing = True
                lane.outbound.put((None, "exit", {}, None))
        deadline = time.monotonic() + 5
        for lane in lanes:
            if lane.thread.ident is not None:
                lane.thread.join(timeout=max(0, deadline - time.monotonic()))
