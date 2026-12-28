import { measuredCurrentMatch, UNAVAILABLE, type DataDetail, type DataMetricKey, type DataPoint } from "./data-browser.ts"

// Display precision only. Measurements and comparisons retain their original values.
export function compactReading(value: number | null | undefined, digits = 2, signed = false): string {
  if (value == null || !Number.isFinite(value)) return UNAVAILABLE
  if (value === 0) return "0"
  const magnitude = Math.abs(value)
  // Never present a non-zero measurement as zero when it is below the display resolution.
  const rounded = Number(magnitude.toFixed(digits)) || Number(magnitude.toPrecision(2))
  const text = rounded >= 1e7 || rounded < 1e-6
    ? rounded.toExponential(2).replace(/\.?0+e/, "e").replace("e+", "e")
    : String(rounded)
  return (value < 0 ? "−" : signed ? "+" : "") + text
}

export function metricDigits(key: DataMetricKey) {
  return key === "voltageV" || key === "fwhmNm" ? 3 : 2
}

export function readingChange(base: number | null | undefined, other: number | null | undefined) {
  const difference = base != null && other != null ? other - base : NaN
  const relative = base && Number.isFinite(base) ? difference / base * 100 : NaN
  return {
    delta: Number.isFinite(difference) ? difference : null,
    percent: Number.isFinite(relative) ? relative : null,
  }
}

// A single report can distinguish two rows at one current by rowId. Comparison
// cannot, so it must never use the first row of an ambiguous match.
export function readingColumns(details: DataDetail[], current: number | undefined, point: DataPoint | undefined, baselineIndex: number) {
  const columns = details.map(({ record, points }, index) => {
    const match = details.length === 1
      ? { item: point ?? null, status: point ? "精确实测点" : "缺测" }
      : measuredCurrentMatch(points, current ?? NaN)
    return { record, index, ...match }
  })
  if (baselineIndex > 0 && baselineIndex < columns.length) {
    columns.unshift(...columns.splice(baselineIndex, 1))
  }
  return columns
}
