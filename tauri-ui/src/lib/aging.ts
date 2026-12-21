export const agingUnits = {
  min: { label: "分钟", ms: 60_000 },
  h: { label: "小时", ms: 3_600_000 },
  d: { label: "天", ms: 86_400_000 },
} as const

export type AgingUnit = keyof typeof agingUnits
export type AgingSchedule = {
  durationMs: number
  intervalMs: number
  durationUnit: AgingUnit
  intervalUnit: AgingUnit
}

export const defaultAgingSchedule: AgingSchedule = {
  durationMs: 7_200_000, intervalMs: 300_000, durationUnit: "h", intervalUnit: "min",
}

export function agingTime(ms: number, unit: AgingUnit) {
  return Number((ms / agingUnits[unit].ms).toPrecision(12))
}

export function agingSummary(config: { agingSchedule?: AgingSchedule | null; agingRecordMinutes: string }) {
  const legacy = config.agingSchedule ? null : agingPlan(config.agingRecordMinutes)
  const schedule: AgingSchedule = config.agingSchedule ?? {
    ...defaultAgingSchedule,
    durationMs: Math.round((legacy?.endMinutes ?? 0) * 60_000),
    intervalMs: Math.round((legacy?.points.find(point => point > 0) ?? 0) * 60_000),
    durationUnit: "min",
  }
  const { durationMs, intervalMs } = schedule
  const valid = [durationMs, intervalMs].every(ms => Number.isSafeInteger(ms) && ms > 0)
  const count = legacy?.points.length ?? (valid ? 1 + Math.ceil(durationMs / intervalMs) : 0)
  const error = !valid ? "老化总时长和记录间隔必须大于 0"
    : count > 1_048_575 ? "记录点超出 Excel 单表行数，请增大记录间隔" : ""
  return { schedule, count, error, legacy: Boolean(legacy) }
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
  if (points[0] !== 0) points.unshift(0)
  return { points, endMinutes: points[points.length - 1] }
}
