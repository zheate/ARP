import test from "node:test"
import assert from "node:assert/strict"
import { canCompare, recentTests, reportCurrents, selectionColors } from "./report-selection.ts"
import { measuredCurrentMatch, type DataPoint, type DataRecord } from "./data-browser.ts"

const series = (...currents: number[]) => ({
  points: currents.map((currentA, rowId) => ({ currentA, rowId }) as DataPoint),
})
test("compare starts at the highest common measurement, keeps other measured points and flags repeated rows", () => {
  const first = series(12, 2, 8, 8, 20)
  const second = series(8, 12.00000001, 16, 2)
  assert.deepEqual(reportCurrents([first, second, series(2, 12, 8)]), { currents: [2, 8, 12, 16, 20], highestCommon: 12 })
  assert.equal(measuredCurrentMatch(first.points, 8).status, "重复电流点")
  assert.equal(measuredCurrentMatch(second.points, 12).item?.currentA, 12.00000001)
  assert.equal(measuredCurrentMatch(first.points, 16).status, "缺测")
  assert.deepEqual(reportCurrents([first, series(1, 3, NaN)]), { currents: [1, 2, 3, 8, 12, 20], highestCommon: undefined })
})
test("same-SN quick comparison prioritizes recent readable sessions without changing history", () => {
  const tests = [2, 4, NaN, 6, 8, 10, 12, 14, 16].map(
    (timeMs, i) =>
      ({ id: String(i), timeMs, readStatus: i === 8 ? "error" : "readable", pointCount: i === 7 ? 0 : 2 }) as DataRecord,
  )
  const ready = recentTests(tests).filter(canCompare).slice(0, 5)
  assert.deepEqual(
    ready.map((x) => x.timeMs),
    [12, 10, 8, 6, 4],
  )
  assert.equal(tests[0].timeMs, 2)
  const original = selectionColors({}, ready)
  const replacement = selectionColors(original, [...ready.slice(1), tests[0]])
  assert.equal(new Set(Object.values(replacement)).size, 5)
  for (const r of ready.slice(1)) assert.equal(replacement[r.id], original[r.id])
})
