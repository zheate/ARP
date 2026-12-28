import assert from "node:assert/strict"
import test from "node:test"
import type { DataDetail, DataPoint } from "./data-browser.ts"
import { compactReading, metricDigits, readingChange, readingColumns } from "./report-readings.ts"

test("report formatting removes padding, retains signs and does not turn missing or small readings into zero", () => {
  assert.equal(compactReading(20, 6), "20")
  assert.equal(compactReading(29.760192, metricDigits("powerW")), "29.76")
  assert.equal(compactReading(2.455, metricDigits("voltageV")), "2.455")
  assert.equal(compactReading(0.516, metricDigits("fwhmNm")), "0.516")
  assert.equal(compactReading(-0, 2, true), "0")
  assert.equal(compactReading(0.00043, 2, true), "+0.00043")
  assert.equal(compactReading(-0.0000001, 6), "−1e-7")
  for (const missing of [undefined, null, NaN, Infinity, -Infinity]) assert.equal(compactReading(missing), "—")
})

test("compute before rounding and distinguish percentage points from relative change", () => {
  const base = 63.68431034482759
  const other = 58.25656050955415
  const result = readingChange(base, other)
  assert.equal(result.delta, other - base)
  assert.equal(result.percent, (other - base) / base * 100)
  assert.equal(compactReading(result.delta, 2, true), "−5.43")
  assert.equal(compactReading(readingChange(other, base).delta, 2, true), "+5.43")
  assert.deepEqual(readingChange(0, 2.32), { delta: 2.32, percent: null })
  assert.deepEqual(readingChange(2.32, 0), { delta: -2.32, percent: -100 })
  for (const missing of [undefined, null, NaN, Infinity, -Infinity]) {
    assert.deepEqual(readingChange(missing, 1), { delta: null, percent: null })
    assert.deepEqual(readingChange(1, missing), { delta: null, percent: null })
  }
})

test("an explicit row survives a repeated current only in single mode; comparisons retain the correct baseline and color indices", () => {
  const record = (...currents: number[]) => ({
    points: currents.map((currentA, i) => ({ currentA, rowId: i + 1, powerW: i + 1 } as DataPoint)),
  } as DataDetail)
  const repeated = record(4, 4.00000009)
  const row = repeated.points[1]
  assert.equal(readingColumns([repeated], 4, row, 0)[0].item, row)
  const details = [repeated, record(2), record(4), record(4.0000001), record(4)]
  const columns = readingColumns(details, 4, row, 2)
  assert.deepEqual(columns.map(column => column.index), [2, 0, 1, 3, 4])
  assert.deepEqual(columns.map(column => column.status), ["精确实测点", "重复电流点", "缺测", "容差匹配", "精确实测点"])
  assert.deepEqual(columns.map(column => column.item?.powerW), [1, undefined, undefined, 1, 1])
  assert.equal(details[0], repeated)
})
