import assert from "node:assert/strict"
import test from "node:test"
import { measurementVerdict, pibMeasurement } from "./measurement-verdict.ts"

test("a verdict requires a finite, live measurement, never stale or invalid values", () => {
  for (const value of [NaN, Infinity, -Infinity]) assert.equal(measurementVerdict(value, "live", true).label, "数据无效")
  for (const value of [null, undefined]) assert.equal(measurementVerdict(value, "live", true).label, "无实时数据")
  assert.equal(measurementVerdict(976, "stale", true).label, "数据过期")
  assert.equal(measurementVerdict(976, "invalid", true).label, "数据无效")
  assert.equal(measurementVerdict(976, undefined, true).tone, "muted")
})
test("valid limit decisions carry text and semantic color without changing the value", () => {
  assert.deepEqual(measurementVerdict(0, "live", true), { label: "达标", tone: "success" })
  assert.deepEqual(measurementVerdict(0.776, "live", false), { label: "超限", tone: "danger" })
})

test("PIB uses the bridge percentage exactly once and distinguishes zero from unavailable", () => {
  for (const percent of [0, 0.98, 1, 94.999, 95, 100]) {
    const result = pibMeasurement(percent, "live", 95)
    assert.equal(result.percent, percent)
    assert.equal(result.verdict.label, percent >= 95 ? "达标" : "超限")
  }
  for (const value of [null, NaN, -1, 101]) {
    assert.equal(pibMeasurement(value, "live", 95).verdict.label, "数据无效")
  }
  assert.equal(pibMeasurement(99, "stale", 95).verdict.label, "数据过期")
})
