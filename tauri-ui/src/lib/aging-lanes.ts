import type { AppConfiguration, BackendSnapshot } from "./backend"

export type AgingSnapshot = BackendSnapshot & {
  generation: number
  voltageSent: number | null
  configuration: AppConfiguration
  trend: Array<[number, number]>
}
export type AgingLane = { number: number; snapshot: AgingSnapshot | null; fault: string; pending: boolean }
export type AgingOverview = { lanes: AgingLane[] }

export function agingMetrics(s: AgingSnapshot) {
  const { automaticTest: auto, trend, devices, safety } = s
  const completed = auto.state === "completed"
  const first = trend[0]?.[1]
  const meter = devices.powerMeter
  const power = completed ? trend[trend.length - 1]?.[1] : meter.quality === "live" && meter.ready ? meter.powerW : null
  const decay = first > 0 && power != null ? (first - power) / first * 100 : null
  const total = (s.configuration.agingSchedule?.durationMs ?? 0) / 1000
  const elapsed = Math.min(total, Math.floor(auto.currentDwellElapsedS ?? 0))
  const fault = (safety.shutdown.requested && !safety.shutdown.confirmed && auto.state !== "ramping_down")
    || (completed && auto.terminalOutcome !== "succeeded" && auto.terminalOutcome !== "stopped_shutdown_confirmed")
    || auto.exportStatus === "failed"
  return { completed, power, decay, elapsed, remaining: total - elapsed, fault }
}

export function durationClock(seconds: number) {
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, Math.floor(seconds) % 60]
    .map(n => String(n).padStart(2, "0")).join(":")
}
