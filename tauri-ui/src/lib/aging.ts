const serialStepA = 0.5
const serialIntervalS = 0.2
export const serialAgingRampHint = `升降流每步 ${serialStepA} A，间隔 ${serialIntervalS} s`

export function serialAgingRamp(targetCurrentA: number) {
  return {
    initialCurrentA: Math.min(serialStepA, targetCurrentA),
    currentStepA: serialStepA,
    rampDownStepA: serialStepA,
    rampDownIntervalS: serialIntervalS,
  }
}

export const agingUnits = {
  min: { label: "分钟", ms: 60_000 },
  h: { label: "小时", ms: 3_600_000 },
  d: { label: "天", ms: 86_400_000 },
} as const

export type AgingUnit = keyof typeof agingUnits
export const settleUnits = { s: { label: "秒", ms: 1000 }, ...agingUnits } as const
export type SettleUnit = keyof typeof settleUnits

export type AgingSchedule = {
  durationMs: number
  intervalMs: number
  settleMs?: number
  settleUnit?: SettleUnit
  durationUnit: AgingUnit
  intervalUnit: AgingUnit
}

export const defaultAgingSchedule: AgingSchedule = {
  durationMs: 7_200_000, intervalMs: 300_000, durationUnit: "h", intervalUnit: "min",
}

export function agingTime(ms: number, unit: AgingUnit) {
  return Number((ms / agingUnits[unit].ms).toPrecision(12))
}

// Bound repeating decimals to the precision of the millisecond schedule.
// Changing a unit never writes this display value back to the schedule.
export function agingInputTime(ms: number, unit: SettleUnit) {
  const scale = settleUnits[unit].ms
  const value = ms / scale
  const compact = Number(value.toFixed(Math.ceil(Math.log10(scale))))
  return Math.round(compact * scale) === ms ? compact : value
}

export function agingSummary(config: { agingSchedule?: AgingSchedule | null; agingRecordMinutes: string }) {
  const legacy = config.agingSchedule ? null : agingPlan(config.agingRecordMinutes)
  const schedule: AgingSchedule = config.agingSchedule ?? {
    ...defaultAgingSchedule,
    durationMs: Math.round((legacy?.endMinutes ?? 0) * 60_000),
    intervalMs: Math.round((legacy?.points.find(point => point > 0) ?? 0) * 60_000),
    durationUnit: "min",
  }
  const { durationMs, intervalMs, settleMs = 0 } = schedule
  const settleError = Number.isSafeInteger(settleMs) && settleMs >= 0 ? "" : "首点稳定时长必须为非负数，精度为 1 毫秒"
  const valid = [durationMs, intervalMs].every(ms => Number.isSafeInteger(ms) && ms > 0)
  const count = legacy?.points.length ?? (valid ? Math.ceil(durationMs / intervalMs) : 0)
  const error = !valid ? "老化总时长和记录间隔必须大于 0"
    : count > 1_048_575 ? "记录点超出 Excel 单表行数，请增大记录间隔" : settleError
  return { schedule, count, error, settleError, legacy: Boolean(legacy) }
}

export function isAgingScript(id?: string) {
  return id === "aging" || id === "timed-aging"
}

export function agingPlan(value: string = "") {
  if (!value) return null
  const fields = value.trim().split(/\s*[,，;；]\s*|\s+/)
  const points = fields.map(Number)
  if (fields.some(field => !/^[0-9]+(?:\.[0-9]+)?$/.test(field))
    || points.some((point, index) => !Number.isFinite(point * 60) || (index > 0 && point <= points[index - 1]))
    || points[points.length - 1] <= 0) return null
  if (points[0] === 0) points.shift()
  return { points, endMinutes: points[points.length - 1] }
}
