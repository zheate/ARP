export type Range = readonly [number, number]
export type Viewport = { auto: Range; full: Range }
type Point = readonly [number, number | "-", ...number[]]
type Trace = readonly Point[]

function extent(low: number, high: number, fallback: number, margin: number): Range {
  if (!Number.isFinite(low) || !Number.isFinite(high)) return [0, 1]
  const pad = high > low ? (high - low) * margin : fallback
  return [low - pad, high + pad]
}

export function horizontalRange(lines: Trace[], time: boolean): Viewport {
  let low = Infinity, high = -Infinity
  for (const line of lines) for (const [x, y] of line) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue
    low = Math.min(low, x)
    high = Math.max(high, x)
  }
  const [min, max] = extent(low, high, time ? 1000 : Math.max(.05, Math.abs(low) * .03), .065)
  const auto: Range = !time && low >= 0 ? [Math.max(0, min), max] : [min, max]
  return { auto, full: auto }
}

// Label the measured currents directly when there is room for each one.
export function currentTicks(lines: Trace[], [left, right]: Range, width: number) {
  const values = new Set<number>()
  for (const line of lines) for (const [x, y] of line) {
    if (y !== "-" && Number.isFinite(y) && x >= left && x <= right) values.add(x)
    if (values.size > Math.floor(width / 58)) return undefined
  }
  if (values.size < 2) return undefined
  const ticks = [...values].sort((a, b) => a - b)
  return ticks.every((x, i) => !i || (x - ticks[i - 1]) * width >= 45 * (right - left)) ? ticks : undefined
}

// Include the neighbors of the visible segment when zoomed between sparse samples.
export function verticalRange(lines: Trace[], [left, right]: Range, kind: "power" | "spectrum" | "metric"): Range {
  let low = Infinity, high = -Infinity
  for (const line of lines) {
    let previous: Point | undefined
    for (const point of line) {
      const [x, y] = point
      if (y === "-" || !Number.isFinite(y)) { previous = undefined; continue }
      if (x >= left && x <= right) {
        low = Math.min(low, y)
        high = Math.max(high, y)
      }
      if (previous && previous[1] !== "-" && ((previous[0] < left && x > left) || (previous[0] < right && x > right))) {
        for (const edge of [left, right]) {
          if (previous[0] < edge && x > edge) {
            // Bounds of the rendered straight segment only. No synthetic measurement.
            const atEdge = previous[1] + (y - previous[1]) * ((edge - previous[0]) / (x - previous[0]))
            low = Math.min(low, atEdge)
            high = Math.max(high, atEdge)
          }
        }
      }
      previous = point
    }
  }
  if (!Number.isFinite(low)) return [0, 1]
  if (kind === "metric" || (kind === "spectrum" && (low > .2 * high || high <= 0))) return extent(low, high, Math.max(.001, Math.abs(low) * .00001), .12)
  low = Math.min(0, low)
  high = Math.max(0, high)
  const span = high - low || 1
  // Leave room for negative dark noise without reserving a whole negative tick.
  return [low < 0 ? low - span * .025 : 0, high + span * .1]
}

export type Peak = { x: number; y: number; half?: Range }

// Display-only half-height markers follow spectrum_math.py's first and last
// absolute half-maximum crossings. The saved FWHM remains authoritative.
function halfHeight(line: Trace, peak: number): Range | undefined {
  const level = peak / 2
  let left: number | undefined, right: number | undefined
  for (let i = 1; i < line.length; i++) {
    const [x0, y0] = line[i - 1], [x1, y1] = line[i]
    if (y0 === "-" || y1 === "-" || y0 === y1 || x0 === x1) continue
    if ((y0 - level) * (y1 - level) > 0) continue
    const x = x0 + (x1 - x0) * (level - y0) / (y1 - y0)
    if (left === undefined) left = x
    else right = x
  }
  return left !== undefined && right !== undefined && right > left ? [left, right] : undefined
}

/** Estimate display support independently per trace so a weak scan isn't
 * hidden by a brighter one. No point is removed from the underlying series. */
export function spectrumRange(lines: Trace[], minimumHalfWidth = 5): Viewport & { peak?: Peak; maximum: number } {
  let min = Infinity, max = -Infinity, start = Infinity, end = -Infinity, maximum = 0
  let peak: Peak | undefined
  for (const line of lines) {
    let top = -Infinity, center = 0, floor = Infinity, supportLow = Infinity, supportHigh = -Infinity
    const changes: number[] = []
    let previous: number | undefined
    for (const [x, y] of line) {
      if (y === "-" || !Number.isFinite(x) || !Number.isFinite(y)) continue
      min = Math.min(min, x)
      max = Math.max(max, x)
      floor = Math.min(floor, y)
      if (y > top) { top = y; center = x }
      if (previous !== undefined) changes.push(Math.abs(y - previous))
      previous = y
    }
    maximum = Math.max(maximum, top)
    if (top <= 0 || top === floor) continue
    changes.sort((a, b) => a - b)
    const noise = changes.length >= 12 ? changes[Math.floor(changes.length / 2)] : 0
    const threshold = Math.max(0, floor) + Math.max(.025 * (top - Math.max(0, floor)), 6 * noise)
    if (threshold >= top) continue
    for (const [x, y] of line) {
      if (y === "-" || y < threshold || !Number.isFinite(x) || !Number.isFinite(y)) continue
      supportLow = Math.min(supportLow, x)
      supportHigh = Math.max(supportHigh, x)
    }
    const pad = (supportHigh - supportLow) * .15
    start = Math.min(start, center - minimumHalfWidth, supportLow - pad)
    end = Math.max(end, center + minimumHalfWidth, supportHigh + pad)
    if (lines.length === 1) peak = { x: center, y: top, half: halfHeight(line, top) }
  }
  const full = extent(min, max, .5, 0)
  const auto: Range = start < end && max > min
    ? [Math.max(min, start), Math.min(max, end)] : full
  return { full, auto, peak, maximum: maximum || 1 }
}

export function moveRange(full: Range, left: number, span: number): Range {
  const width = full[1] - full[0]
  if (span >= width) return full
  const start = Math.max(full[0], Math.min(full[1] - span, left))
  return [start, start + span]
}
