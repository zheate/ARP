import { finiteNumber, type DataDetail, type DataMetricKey, type SpectrumSeries } from "./data-browser.ts"
import { horizontalRange, spectrumRange, type Range } from "./report-ranges.ts"
import { reportCurrents } from "./report-selection.ts"
import { compactReading } from "./report-readings.ts"
import type { Sample } from "./report-traces.ts"

type Measurement = { currentA: number; rowId?: number; value?: number | null }

/** Keep every native coordinate in the curves. The comparison cursor alone
 * groups currents to six decimals, the same rule as measuredCurrentMatch. */
export function currentPlotData(details: DataDetail[], key: DataMetricKey) {
  const traces = details.map(detail => detail.points
    .filter(point => Number.isFinite(point.currentA))
    .map((point): Sample => [point.currentA, finiteNumber(point[key]) ? point[key] : "-", point.rowId])
    .sort((a, b) => a[0] - b[0]))
  const comparison = details.length > 1 ? reportCurrents(details) : null
  const stops: Measurement[] = comparison
    ? comparison.currents.map(currentA => ({ currentA }))
    : (traces[0] ?? []).map(([currentA, y, rowId]) => ({ currentA, rowId, value: y === "-" ? null : y }))

  const start = stops[0]?.currentA, end = stops[stops.length - 1]?.currentA
  // A point can still carry a spectrum and other readings if this metric is missing.
  const range: Range = start !== undefined && end !== undefined && start < end
    ? [Math.min(start, ...traces.map(t => t[0]?.[0] ?? start)), Math.max(end, ...traces.map(t => t[t.length - 1]?.[0] ?? end))]
    : horizontalRange(traces, false).auto
  const common = comparison?.highestCommon
  const endIndex = common == null ? stops.length - 1 : stops.findIndex(s => s.currentA === common)
  return { traces, stops, endIndex, bounds: { full: range, auto: range } }
}

/** A click in a measurement's column selects its actual x, never an interpolated
 * value. For duplicate x, resolve by ordinate within the selected scan only. */
export function nearestMeasurement(stops: Measurement[], [left, right]: Range, x: number, y: number) {
  let closest: Measurement | undefined
  let dx = Infinity, dy = Infinity
  for (const stop of stops) {
    if (stop.currentA < left || stop.currentA > right) continue
    const horizontal = Math.abs(stop.currentA - x)
    const vertical = stop.value == null ? Infinity : Math.abs(stop.value - y)
    if (horizontal < dx || (horizontal === dx && vertical < dy)) {
      closest = stop
      dx = horizontal
      dy = vertical
    }
  }
  return closest
}

// Reserve room for the selected current before dropping crowded labels.
// Thinning applies only to the ticks, never to the samples or selection targets.
export function measurementTicks(stops: Measurement[], [left, right]: Range, selected: number | undefined, width: number, fontSize: number) {
  const position = (current: number) => (current - left) * width / (right - left)
  const halfWidth = (value: number) => compactReading(value, 6).length * fontSize * .32
  const visible = selected != null && selected >= left && selected <= right
  const chosen = visible ? position(selected) : Infinity
  const reserved = visible ? halfWidth(selected) + fontSize * .55 + (width < 330 ? 3 : 6) : 0
  const ticks: number[] = visible ? [selected] : []
  let lastRight = -Infinity
  for (const { currentA } of stops) {
    if (currentA < left || currentA > right) continue
    const at = position(currentA), margin = halfWidth(currentA)
    if (at - margin < lastRight || Math.abs(at - chosen) < reserved + margin + 2) continue
    ticks.push(currentA)
    lastRight = at + margin + 8
  }
  return ticks.length ? ticks.sort((a, b) => a - b) : undefined
}

/** Round only the display bounds, keeping the underlying native spectrum and
 * its half-height calculation intact. A moving narrow peak should remain
 * visible against stable wavelength ticks as the current changes. */
export function focusedSpectrumData(spectra: readonly (SpectrumSeries | null)[]) {
  const traces = spectra.map(scan => {
    const data: Sample[] = []
    scan?.wavelengthNm.forEach((x, i) => {
      const y = scan.intensity[i]
      if (Number.isFinite(x) && Number.isFinite(y)) data.push([x, y, i])
    })
    return data.sort((a, b) => a[0] - b[0])
  })
  const { auto, full } = spectrumRange(traces, 1.45)
  const left = Math.max(full[0], Math.floor(auto[0]))
  const right = Math.min(full[1], Math.ceil(auto[1]))
  return { traces, bounds: { full, auto: [left, right] as Range } }
}

/** Use nice tick intervals on the raw axis. Keep negative dark noise without
 * spending a full tick of height on it. Scaling is applied to labels only. */
export function verticalTicks([low, high]: Range, count: number) {
  const ideal = (high - low) / count
  const order = 10 ** Math.floor(Math.log10(ideal))
  const interval = ([1, 2, 5, 10].find(i => i * order >= ideal) ?? 10) * order
  const first = Math.ceil(low / interval)
  const last = Math.ceil(high / interval)
  const ticks = Array.from({ length: last - first + 1 }, (_, i) => (first + i) * interval)
  return { max: last * interval, ticks }
}
