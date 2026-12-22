"""Four isolated aging processes and the shared physical-device interlock."""
from __future__ import annotations

import multiprocessing
import queue
import threading
import time
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager
from uuid import uuid4

from combined_test.devices import extract_power_resource_name, normalize_power_resource_name
from .aging_worker import ACTIONS, serve
from .device_aliases import resource_field

COUNT = 4
ACQUIRE = {"powerMeter.setRelativeZero", "powerSupply.connect", "powerMeter.start", "automatic.start", "tec.connect"}


def device_keys(config, supply, meter, sn=False):
    keys = set()
    if supply:
        kind = config["powerSupplyKind"]
        resource = normalize_power_resource_name(config[resource_field(kind)])
        if resource:
            keys.add(resource)
    if meter:
        resource = normalize_power_resource_name(extract_power_resource_name(config["powerMeterResource"]))
        if resource:
            if resource in keys:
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
        self.updated = time.monotonic()
        self.error = ""
        self.pending = {}
        self.outbound = queue.SimpleQueue()
        self.stop_future = None
        self.notify = backend.notify
        self.last_alarm = ""
        self.reserved = set()
        self.scanning = False
        context = multiprocessing.get_context("spawn")
        self.pipe, child = context.Pipe()
        defaults = {"profiles": backend.device_profiles, "outputDir": backend.configuration["outputDir"]}
        self.process = context.Process(target=serve, name=f"aging-{number}",
                                       args=(child, backend.settings.path.parent, number, defaults))
        self.process.start()
        child.close()
        threading.Thread(target=self.write, daemon=True, name=f"aging-commands-{number}").start()
        threading.Thread(target=self.read, daemon=True, name=f"aging-state-{number}").start()

    def write(self):
        # A hung driver must not make a pipe write block the cross-station lock.
        try:
            while True:
                packet = self.outbound.get()
                self.pipe.send(packet)
                if packet[1] == "exit":
                    return
        except OSError:
            self.lost()

    def lost(self):
        with self.lock:
            self.error = "进程中断，输出状态未知，请立即检查实体电源"
            for future in self.pending.values():
                future.set_exception(RuntimeError(self.error))
            self.pending.clear()

    def report_fault(self):
        alarm = self.fault()
        if self.state and not alarm:
            auto = self.state["automaticTest"]
            shutdown = self.state["safety"]["shutdown"]
            if shutdown["requested"] and not shutdown["confirmed"]:
                alarm = shutdown["reason"] or "下电未确认"
            elif auto["terminalOutcome"] in {"aborted_shutdown_confirmed", "shutdown_unconfirmed"}:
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
                        if not self.pending:
                            self.reserved.clear()
                            self.scanning = False
                        if error:
                            future.set_exception(RuntimeError(error))
                        else:
                            future.set_result(state)
                self.report_fault()
        except (OSError, EOFError):
            self.lost()
            self.report_fault()

    def fault(self):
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

    def overview(self, *, initialize=False):
        with self.lock:
            if initialize and not self.stopping:
                for n in range(1, COUNT + 1):
                    if n not in self.lanes:
                        self.lanes[n] = Lane(n, self.backend, self.lock)
            return {"lanes": [
                {"number": lane.number, "snapshot": lane.state, "fault": lane.fault(),
                 "pending": bool(lane.pending)} for lane in self.lanes.values()
            ]}

    def _check(self, n, keys):
        others = set()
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
            scanning = scanning or lane.detecting()
        if keys & others:
            raise ValueError("设备端口、探头或产品 SN 已被其他工位或测试页面占用")
        if scanning:
            raise ValueError("其他工位正在识别设备，请等待识别结束")
        return tuple(key for key in others if key.startswith(("ASRL", "OPHIR::USB::")))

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
            if self.lanes:
                self.backend.reserved_resources = self._check(0, keys)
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
        if method in {"aging.open", "aging.overview"}:
            return self.overview(initialize=method == "aging.open")
        if method not in {"aging.command", "aging.stop"}:
            raise ValueError("未知老化指令")
        n = params.get("lane")
        action = "stop" if method == "aging.stop" else params.get("action")
        args = params.get("args", {})
        with self.lock:
            if type(n) is not int or n not in self.lanes or not isinstance(args, dict):
                raise ValueError("老化工位未就绪")
            lane = self.lanes[n]
            if method != "aging.stop":
                if action not in ACTIONS or not lane.state or lane.pending or self.stopping:
                    raise ValueError("工位未就绪或有操作正在执行")
                if lane.fault():
                    raise RuntimeError(lane.fault())
                if lane.detecting():
                    raise ValueError("请等待设备识别完成")
                if params.get("runtimeId") != lane.state["backend"]["runtimeId"] or params.get("generation") != lane.state["generation"]:
                    raise ValueError("工位状态已更新，请重新确认")
                if action in ACQUIRE or action == "device.refresh":
                    keys = occupied(lane.state, action)
                    scan = action == "device.refresh"
                    args = {**args, "_reserved": self._check(n, keys)}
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
            for n, lane in self.lanes.items():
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
        for lane in self.lanes.values():
            lane.outbound.put((None, "exit", {}, None))
        for lane in self.lanes.values():
            lane.process.join(timeout=5)
            lane.pipe.close()
