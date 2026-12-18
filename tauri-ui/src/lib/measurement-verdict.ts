export type MeasurementVerdict = { label: string; tone: "success" | "danger" | "muted" }

/** Presentation only: no rounding, normalization, filtering or acquisition decisions. */
export function measurementVerdict(value: number | null | undefined, quality: string | undefined, passes: boolean): MeasurementVerdict {
  if (quality === "stale") return { label: "数据过期", tone: "muted" }
  if (quality === "invalid" || typeof value === "number" && !Number.isFinite(value)) return { label: "数据无效", tone: "muted" }
  if (quality !== "live" || value == null) return { label: "无实时数据", tone: "muted" }
  return passes ? { label: "达标", tone: "success" } : { label: "超限", tone: "danger" }
}

// The bridge sends percentages, including values at or below 1%.
export function pibMeasurement(value: number | null | undefined, quality: string | undefined, minimum: number) {
  const invalid = quality === "live" && (value == null || !Number.isFinite(value) || value < 0 || value > 100)
  const percent = quality === "live" && !invalid ? value ?? null : null
  return { percent, invalid, verdict: measurementVerdict(percent, invalid ? "invalid" : quality, percent !== null && percent >= minimum) }
}
