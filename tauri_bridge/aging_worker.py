"""One dedicated timed-aging station. Only this process opens its two instruments."""
from __future__ import annotations

import math
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from combined_test.automation import MIN_POWER_SUPPLY_COMMAND_INTERVAL_S
from .settings import JsonSettings
from .station_support import TIMED_AGING_SCRIPT_ID

# No general-purpose nested dispatch from the renderer.
ACTIONS = frozenset({
    "app.configure", "device.refresh", "device.rename",
    "powerSupply.connect", "powerSupply.disconnect", "powerSupply.setVoltage",
    "powerSupply.setOutput", "powerSupply.read", "powerMeter.start", "powerMeter.stop",
    "powerMeter.background.learn", "powerMeter.background.cancel", "powerMeter.setRelativeZero", "powerMeter.profile.create", "powerMeter.profile.save",
    "powerMeter.profile.restore", "powerMeter.profile.select", "powerMeter.profile.delete",
    "automatic.start", "automatic.nextDevice", "automatic.retryExport",
})


def create_backend(root: Path, number: int, defaults: dict):
    from .headless_backend import HeadlessBackend
    settings = JsonSettings(root / f"aging-{number}" / "settings.json")
    if not settings.path.exists():
        settings.update({
            "runtime/deviceProfiles": defaults["profiles"],
            "runtime/configuration": {
                "outputDir": defaults["outputDir"], "selectedScriptId": TIMED_AGING_SCRIPT_ID,
                "station": f"老化工位 {number:02d}", "targetCurrentA": 12.0,
                "agingSchedule": {"durationMs": 28_800_000, "intervalMs": 300_000,
                                  "durationUnit": "h", "intervalUnit": "min"},
            },
        })
    backend = HeadlessBackend(settings, aging_worker=True)
    backend.configuration["sn"] = ""
    backend.aging_voltage_sent = None
    backend.discovery.start_remembered_device_discovery(include_spectrum=False)
    return backend


def execute(backend, action, args, generation):
    st = backend.runtime
    if action == "stop":
        # Synchronize with a connect that was already inside the station lock.
        with st._lock:
            connected = st.power_supply_controller is not None
        if connected or st.power_meter_reader or st.automatic.state.value not in {"idle", "completed"}:
            backend._stop_all()
        elif st.shutdown_requested and not st.shutdown_confirmed:
            raise RuntimeError("该工位此前下电未确认，请核查实体电源")
        return
    if action not in ACTIONS:
        raise ValueError("无效的老化操作")
    backend.reserved_resources = args.pop("_reserved", ())
    with st.command_safety.command(generation):
        state = st.automatic.state.value
        if action in {"automatic.nextDevice", "automatic.retryExport"}:
            if state != "completed":
                raise ValueError("测试尚未结束")
            if action == "automatic.nextDevice" and st.export_status in {"failed", "exporting"}:
                raise ValueError("请先完成记录保存")
        elif state != "idle":
            raise ValueError("请先结束测试并更换产品")
        if action == "device.refresh" and args.get("device") not in {"powerSupply", "powerMeter"}:
            raise ValueError("老化仅使用电源和功率计")
        if action == "app.configure":
            args = {**args, "selectedScriptId": TIMED_AGING_SCRIPT_ID,
                    "station": st.configuration["station"], "currentPlanMode": "range"}
            if not args.get("agingSchedule", st.configuration.get("agingSchedule")):
                raise ValueError("请设置老化时长和记录间隔")
            if st.power_meter_reader and any(
                args.get(k, st.configuration[k]) != st.configuration[k]
                for k in ("powerMeterResource", "powerMeterDriverKind")
            ):
                raise ValueError("请先停止功率计再更换设备")
        if action in {"powerSupply.connect", "powerSupply.disconnect", "powerSupply.setVoltage"}:
            backend.aging_voltage_sent = None
        if action in {"automatic.start", "powerSupply.setOutput"}:
            if st.power_supply_kind != "ch341" and backend.aging_voltage_sent != st.configuration[f"{st.power_supply_kind}VoltageV"]:
                raise ValueError("请先向本工位电源下发当前电压设置")
            if not str(st.configuration["sn"]).strip():
                raise ValueError("请填写产品 SN")
            meter = backend.snapshot({"view": "data"})["devices"]["powerMeter"]
            if not meter["ready"] or meter["quality"] != "live":
                raise ValueError("请先启动功率计并等待有效读数")
            if not str(st.configuration["outputDir"]).strip():
                raise ValueError("请设置记录目录")
            if st.configuration["targetCurrentA"] <= 0:
                raise ValueError("老化电流必须大于零")
            st._automatic_settings()
        if action == "automatic.start":
            if st.configuration["selectedScriptId"] != TIMED_AGING_SCRIPT_ID:
                raise ValueError("仅支持定时老化")
            args = {}  # always use the exact configuration checked and reserved by the parent
        if action == "powerSupply.setOutput" and (args.get("enabled") is not True or st.power_supply_kind == "ch341"):
            raise ValueError("请使用老化启动或结束并下电")
        backend.dispatch(action, {**args, "workflow": "automatic", "view": "data"},
                         command_generation=generation)
        if action == "powerSupply.setVoltage":
            backend.aging_voltage_sent = args["voltageV"]


def snapshot(backend):
    st = backend.runtime
    snap = backend.snapshot({"view": "data"})
    with st._lock:
        # Bounded transport only. The recorder and workbook retain every scheduled point.
        points = st.aging_power_points
        step = max(1, (len(points) + 599) // 600)
        samples = points[::step]
        if points and samples[-1] is not points[-1]:
            samples.append(points[-1])
        snap["trend"] = [[p["elapsedMinutes"] * 60, p["powerW"]] for p in samples]
        snap["generation"] = st.command_safety.capture()
        snap["voltageSent"] = backend.aging_voltage_sent
        if st.automatic_hold_started_at is not None and st.automatic.state.value != "idle":
            end = st.automatic_finished_at or time.monotonic()
            snap["automaticTest"]["currentDwellElapsedS"] = max(0, end - st.automatic_hold_started_at)
        return snap


def monitor_supply(st, done):
    """Only sample during the constant-current hold. Never queue behind a write."""
    voltage = False
    while not done.wait(1):
        if st.automatic_hold_started_at is None or st.automatic.state.value != "waiting_voltage":
            continue
        if not st._supply_io_lock.acquire(blocking=False):
            continue
        try:
            if st._automatic_stop.is_set() or st.automatic.state.value != "waiting_voltage":
                continue
            if st.power_supply_kind == "ch341":
                remaining = st.automatic.current_dwell_s - (time.monotonic() - st.automatic_hold_started_at)
                if remaining <= 2 * MIN_POWER_SUPPLY_COMMAND_INTERVAL_S or st._power_supply_command_delay() > 0:
                    continue
                st._reserve_power_supply_command(wait=False)
            supply = st._require_power_supply()
            value = float(supply.read_output_voltage() if voltage else supply.read_output_current())
            if not math.isfinite(value):
                raise ValueError("电源读回无效")
            if voltage:
                st.latest_power_supply_output_voltage_v = value
            else:
                st.latest_power_supply_output_current_a = value
            voltage = not voltage
        except Exception as exc:
            st.request_emergency_stop(f"老化电源读回失败：{exc}")
        finally:
            st._supply_io_lock.release()


def serve(pipe, root, number, defaults):
    sys.stdout = sys.stderr
    backend = create_backend(root, number, defaults)
    done = threading.Event()
    write = threading.Lock()

    def publish(request=None, error=""):
        with write:
            pipe.send((request, error, snapshot(backend)))

    def updates():
        while not done.wait(0.4):
            try:
                publish()
            except (OSError, EOFError):
                return

    def command(request, action, args, generation):
        try:
            execute(backend, action, args, generation)
        except Exception as exc:
            publish(request, str(exc) or type(exc).__name__)
        else:
            publish(request)

    ordinary = ThreadPoolExecutor(1)
    safety = ThreadPoolExecutor(1)
    try:
        publish()
        threading.Thread(target=updates, daemon=True).start()
        threading.Thread(target=monitor_supply, args=(backend.runtime, done), daemon=True).start()
        while True:
            request, action, args, generation = pipe.recv()
            if action == "exit":
                break
            if action == "stop":
                backend.runtime.command_safety.invalidate()
                safety.submit(command, request, action, {}, None)
            else:
                ordinary.submit(command, request, action, args, generation)
    except (EOFError, OSError):
        pass
    finally:
        done.set()
        backend.runtime.command_safety.begin_stop()
        try:
            with backend.runtime._lock:
                held = backend.runtime.power_meter_reader or (
                    backend.runtime.power_supply_controller and not backend.runtime.shutdown_confirmed
                )
            if held:
                backend._shutdown()
        finally:
            ordinary.shutdown(cancel_futures=True)
            safety.shutdown()
            backend.export_worker.graceful_stop()
            pipe.close()
