import type { AppConfiguration, BackendSnapshot } from "./backend"
import { agingInputTime, agingUnits, serialAgingRamp, type AgingSchedule } from "./aging.ts"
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
  const first = data[0]?.elapsedMs ?? 0
  const last = data[data.length - 1]?.elapsedMs ?? 0
  const span = last - first
  // Center a single reading. Expand the plot only when another record arrives.
  const padding = span ? span * 0.04 : first || 1
  const xDomain: [number, number] = [first - padding, last + padding]
  const unit = last > agingUnits.d.ms ? "d" : last > agingUnits.h.ms ? "h" : "min"
  const scale = agingUnits[unit].ms
  const xValueFormatter = (ms: number) => agingInputTime(ms, unit) + " " + unit
  // Filter axis labels only. Keep fractional samples at their exact x positions.
  const xTicks = (width: number) => {
    if (!data.length) return []
    // A reduced trace can omit every whole tick. Use the observed time range
    // for intervals shorter than the axis unit, keeping the data untouched.
    const subUnit = intervalMs < scale
    const recorded = data.map(p => p.elapsedMs).filter(ms => ms % scale === 0)
    if (!subUnit && recorded.length < 2) {
      return !recorded.length && unit !== "min" ? [last] : recorded
    }
    const left = subUnit ? Math.ceil(first / scale) * scale : recorded[0]
    const right = subUnit ? Math.floor(last / scale) * scale : recorded[recorded.length - 1]
    if (left >= right) return left === right ? [left] : []
    const labelWidth = Math.max(64, xValueFormatter(right).length * 11)
    const spacing = Math.max((right - left) / 6, (span + 2 * padding) * labelWidth / Math.max(width, 1))
    const ticks = [left]
    if (subUnit) {
      const step = Math.ceil(spacing / scale) * scale
      for (let ms = left + step; ms <= right - spacing; ms += step) ticks.push(ms)
    } else {
      for (const ms of recorded) {
        if (ms - ticks[ticks.length - 1] >= spacing && right - ms >= spacing) ticks.push(ms)
      }
    }
    ticks.push(right)
    return ticks
  }
  return { data, xDomain, xTicks, xValueFormatter }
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
  // Durations have no calendar start date. Use 30-day months and never
  // round a partial day or month up to the next unit.
  const days = Math.floor(seconds / 86400)
  const months = Math.floor(days / 30)
  const withinDay = (seconds % 86400) / 60
  const wholeMinutes = remaining ? Math.min(1439, Math.ceil(withinDay)) : Math.floor(withinDay)
  const hours = Math.floor(wholeMinutes / 60)
  const minutes = wholeMinutes % 60
  const parts = []
  if (months) parts.push(months + "个月")
  if (days % 30) parts.push(days % 30 + "天")
  if (hours) parts.push(hours + "小时")
  if (minutes || !parts.length) parts.push(minutes + "分钟")
  return parts.join("")
}
