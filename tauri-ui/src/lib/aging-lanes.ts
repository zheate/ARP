import type { AppConfiguration, BackendSnapshot } from "./backend"
import { serialAgingRamp, type AgingSchedule } from "./aging.ts"
import { powerChangePercent } from "./power-tooltip.ts"
import { AZ_MAX_VOLTAGE_V, COTEK_MAX_VOLTAGE_V, XFR_MAX_VOLTAGE_V, serialPowerSupply } from "./power-supply.ts"

export type AgingSnapshot = BackendSnapshot & {
  collected?: number
  communicationFault?: string
  feedbackAgeS?: number | null
  recovery?: {
    locked: boolean
    report: string
    supply?: string
    records: { id: string; sn?: string; started?: string; path: string; warning: string
      count?: number; planned?: number; unit?: string; last?: number | null; confirmed?: boolean }[]
  }
  generation: number
  settling?: boolean
  voltageSent: number | null
  configuration: AppConfiguration
  trend: Array<[number, number]>
}
export type AgingLane = { restartable?: boolean; number: number; snapshot: AgingSnapshot | null; fault: string; pending: boolean }
export type AgingOverview = { lanes: AgingLane[] }

export function agingRampFields(config: AppConfiguration, maximum?: number) {
  const currents = [
    ["initialCurrentA", "起始电流"],
    ["currentStepA", "升流步长"],
    ["rampDownStepA", "降流步长"],
  ] as const
  const fixed = config.powerSupplyKind !== "ch341"
  const minimum = fixed ? 0 : 1.1
  const ramp = fixed ? serialAgingRamp(config.targetCurrentA) : config
  const interval = ramp.rampDownIntervalS
  return [
    ...currents.map(([key, name]) => {
      const value = ramp[key]
      const error = !Number.isFinite(value) || value <= 0 ? `${name}必须大于 0 A`
        : Number(value.toFixed(2)) !== value ? `${name}必须是 0.01 A 的整数倍`
        : maximum != null && value > maximum ? `${name}不能超过 ${maximum} A`
        : key === "initialCurrentA" && value > config.targetCurrentA ? "起始电流不能超过老化电流" : ""
      return { key, name, value, unit: "A", min: 0.01, max: maximum, step: "0.01", error, locked: fixed }
    }),
    {
      key: "rampDownIntervalS" as const, name: "降流间隔", value: interval, unit: "s",
      min: minimum, max: undefined, step: "any", locked: fixed,
      error: !Number.isFinite(interval) || interval < minimum ? `降流间隔不能小于 ${minimum} s` : "",
    },
  ]
}

// Saving a voltage in configuration never acknowledges the hardware command.
export function agingVoltage(snap: AgingSnapshot, config: AppConfiguration) {
  const kind = config.powerSupplyKind
  const supply = serialPowerSupply(kind)
  if (!supply) return null
  const { voltageKey, resourceKey } = supply
  const value = config[voltageKey]
  const max = kind === "az" ? AZ_MAX_VOLTAGE_V : kind === "cotek" ? COTEK_MAX_VOLTAGE_V
    : kind === "xfr" ? XFR_MAX_VOLTAGE_V : undefined
  const error = !Number.isFinite(value) || value < 0 ? "请输入有效的电压"
    : max != null && value > max ? `电压不能超过 ${max} V`
    : kind === "az" && Number(value.toFixed(3)) !== value ? "格平电压最多保留三位小数" : ""
  const saved = snap.configuration
  const sameDevice = kind === saved.powerSupplyKind && config[resourceKey] === saved[resourceKey]
    && (kind !== "az" || config.azAddress === saved.azAddress && config.azBaudRate === saved.azBaudRate)
    && (kind !== "cotek" || config.cotekAddress === saved.cotekAddress)
    && (kind !== "ru" || config.ruAddress === saved.ruAddress)
  const psu = snap.devices.powerSupply
  const sent = psu.connected && sameDevice ? snap.voltageSent : null
  const applied = !error && sent != null && sent === value
  const locked = Boolean(psu.connected && psu.outputEnabled !== false)
    || (snap.safety.shutdown.requested && !snap.safety.shutdown.confirmed)
  return {
    voltageKey, value, max, error, sent, applied, locked,
    canSend: Boolean(psu.connected && sameDevice && !locked && !error && !psu.detecting),
    ready: applied && (kind !== "az" || value > 0),
  }
}

export function agingTrend(schedule: AgingSchedule, trend: AgingSnapshot["trend"]) {
  const { durationMs, intervalMs } = schedule
  // Plot only timed records. Zero-minute and live readings stay off the curve.
  const data = trend.map(([seconds, powerW]) => ({ elapsedMs: Math.round(seconds * 1000), powerW }))
    .filter(({ elapsedMs }) => elapsedMs > 0 && (elapsedMs === durationMs || (elapsedMs < durationMs && elapsedMs % intervalMs === 0)))
    // The worker can thin long traces. Each scheduled time still identifies
    // the original record, including the shorter final interval.
    .map(point => ({ ...point, record: Math.ceil(point.elapsedMs / intervalMs) }))
  const first = data[0]?.record ?? 1
  const last = data[data.length - 1]?.record ?? first
  const xDomain: [number, number] = first === last ? [first - 0.5, last + 0.5] : [first, last]
  const xTicks = (width: number) => {
    if (!data.length) return []
    if (first === last) return [first]
    const spacing = Math.max(48, (String(last).length + 1) * 10)
    const divisions = Math.max(1, Math.min(6, Math.floor(width / spacing)))
    const ticks = [first]
    if (divisions > 1) {
      const target = Math.max(1, (last - first) / divisions)
      const scale = 10 ** Math.floor(Math.log10(target))
      const step = (target <= scale ? 1 : target <= 2 * scale ? 2 : target <= 5 * scale ? 5 : 10) * scale
      const gap = (last - first) * spacing / width
      for (let n = Math.ceil((first + gap) / step) * step; n <= last - gap; n += step) ticks.push(n)
    }
    ticks.push(last)
    return ticks
  }
  return { data, xDomain, xTicks, xValueFormatter: (record: number) => String(record) }
}

export function agingMetrics(s: AgingSnapshot) {
  const { automaticTest: auto, trend, devices, safety } = s
  const completed = auto.state === "completed"
  const first = trend.find(([seconds]) => seconds > 0)?.[1]
  const latest = trend[trend.length - 1]?.[1]
  const meter = devices.powerMeter
  const power = completed ? latest : meter.quality === "live" && meter.ready ? meter.powerW : null
  const changePercent = powerChangePercent(latest, first)
  const total = (s.configuration.agingSchedule?.durationMs ?? 0) / 1000
  const elapsed = Math.min(total, Math.max(0, auto.currentDwellElapsedS ?? 0))
  const fault = (safety.shutdown.requested && !safety.shutdown.confirmed && auto.state !== "ramping_down")
    || (completed && auto.terminalOutcome !== "succeeded" && auto.terminalOutcome !== "stopped_shutdown_confirmed")
    || auto.exportStatus === "failed"
  return { completed, power, changePercent, elapsed, remaining: total - elapsed, fault }
}

export function durationClock(seconds: number, remaining = false) {
  if (seconds > 0 && seconds < 60) return (remaining ? Math.ceil(seconds) : Math.floor(seconds)) + "秒"
  const days = Math.floor(seconds / 86400)
  const withinDay = (seconds % 86400) / 60
  // Keep partial days below the next day boundary even for a countdown.
  const wholeMinutes = remaining ? Math.min(1439, Math.ceil(withinDay)) : Math.floor(withinDay)
  const hours = Math.floor(wholeMinutes / 60)
  const minutes = wholeMinutes % 60
  const parts = []
  if (days) parts.push(days + "天")
  if (hours) parts.push(hours + "小时")
  if (minutes || !parts.length) parts.push(minutes + "分钟")
  return parts.join("")
}
