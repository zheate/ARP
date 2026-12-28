import { commonMeasuredCurrents, MAX_COMPARISONS, validTestTime, type DataDetail, type DataRecord } from "./data-browser.ts"

export function canCompare(record: DataRecord) {
  return record.readStatus === "readable" && record.pointCount > 0
}

/** Keep undated records behind dated ones without changing the trend timeline. */
export function recentTests(records: readonly DataRecord[]) {
  return records.slice().sort((a, b) => {
    const ta = validTestTime(a.timeMs) ? a.timeMs : -Infinity
    const tb = validTestTime(b.timeMs) ? b.timeMs : -Infinity
    return ta === tb ? b.id.localeCompare(a.id) : tb - ta
  })
}

export function reportCurrents(details: readonly Pick<DataDetail, "points">[]) {
  const all = new Set<number>()
  for (const detail of details) {
    for (const point of detail.points) {
      if (Number.isFinite(point.currentA)) all.add(Number(point.currentA.toFixed(6)))
    }
  }
  const currents = [...all].sort((a, b) => a - b)
  const shared = commonMeasuredCurrents(details)
  return { currents, highestCommon: shared.length ? shared[shared.length - 1] : undefined }
}

// Colors follow the records, even when the baseline or selection order changes.
export function selectionColors(previous: Record<string, string>, next: readonly DataRecord[]) {
  const palette = Array.from({ length: MAX_COMPARISONS }, (_, i) => "var(--db-series-" + i + ")")
  const used = new Set(next.map((r) => previous[r.id]).filter(Boolean))
  const free = palette.filter((c) => !used.has(c))
  return Object.fromEntries(next.map((r) => [r.id, previous[r.id] ?? free.shift()!]))
}
