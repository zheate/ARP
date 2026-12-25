export type ReportRow = Record<string, number | null>
export type Sample = [x: number, y: number | "-", sourceIndex: number]

/** Each row of an overlay belongs to its own native grid. An absent series key
 * isn't a gap. An explicit missing value (e.g. in a product history) is. */
export function reportTraces(rows: readonly ReportRow[], xKey: string, keys: string[]) {
  const traces = new Map(keys.map(key => [key, [] as Sample[]]))
  rows.forEach((row, index) => {
    const x = row[xKey]
    if (x === null || !Number.isFinite(x)) return
    for (const key of Object.keys(row)) {
      const trace = traces.get(key)
      if (!trace) continue
      const value = row[key]
      trace.push([x, value !== null && Number.isFinite(value) ? value : "-", index])
    }
  })
  return traces
}
