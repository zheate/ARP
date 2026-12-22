import { DEMO_SNAPSHOT } from "@/lib/demo-snapshot"
import type { AgingLane, AgingSnapshot } from "@/lib/aging-lanes"

export function previewLanes(): AgingLane[] {
  return [1, 2, 3, 4].map(number => {
    const snap = structuredClone(DEMO_SNAPSHOT) as AgingSnapshot
    const idle = number === 4
    const done = number === 3
    const elapsed = [18720, 7200, 28800, 0][number - 1]
    const watts = [82.36, 76.18, 81.92, 0][number - 1]
    const drop = [0.35, 0.14, 0.46, 0][number - 1]
    Object.assign(snap.configuration, { sn: idle ? "" : "LD-26082" + number, selectedScriptId: "timed-aging",
      targetCurrentA: 12, agingSchedule: { durationMs: 28800000, intervalMs: 300000, durationUnit: "h", intervalUnit: "min" } })
    Object.assign(snap.automaticTest, { state: idle ? "idle" : done ? "completed" : "waiting_voltage",
      terminalOutcome: done ? "succeeded" : null, currentDwellElapsedS: elapsed,
      exportStatus: done ? "completed" : "idle", canNextDevice: done, detail: "模拟老化数据" })
    Object.assign(snap.devices.powerSupply, { connected: true, outputEnabled: !done && !idle,
      outputCurrentA: done ? 0 : number === 1 ? 12 : 11, outputVoltageV: done ? 0 : number === 1 ? 12.46 : 12.32 })
    Object.assign(snap.devices.powerMeter, { powerW: watts, running: true, ready: true, quality: "live" })
    Object.assign(snap.safety.shutdown, { requested: done || idle, confirmed: done || idle, measuredCurrentA: 0 })
    snap.trend = Array.from({ length: idle ? 0 : 241 }, (_, i) => {
      const fraction = i / 240
      const drift = 0.55 * (Math.exp(-fraction * 54) - Math.exp(-54)) + 0.45 * (1 - fraction)
      return [elapsed * fraction, watts + drop * drift + (i % 240 ? 0.009 * Math.sin(315 * i) + 0.005 * Math.sin(i * 1.9) : 0)]
    })
    return { number, snapshot: snap, pending: false, fault: "" }
  })
}
