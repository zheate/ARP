type PowerRow = Record<string, number | null>

// A trailing window keeps previously drawn samples fixed as new readings arrive.
export function powerDisplayRows(rows: PowerRow[], smoothing: boolean): PowerRow[] {
  if (!smoothing) return rows
  let start = 0
  return rows.map((row, index) => {
    if (!Number.isFinite(row.powerW) || !Number.isFinite(row.elapsedS)) {
      start = index + 1
      return { ...row, displayPowerW: null }
    }
    if (index > start && Number(row.elapsedS) <= Number(rows[index - 1].elapsedS)) start = index
    start = Math.max(start, index - 4)
    let sum = 0
    for (let i = start; i <= index; i++) sum += Number(rows[i].powerW)
    return { ...row, displayPowerW: sum / (index - start + 1) }
  })
}
