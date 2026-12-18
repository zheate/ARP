import assert from "node:assert/strict"
import test from "node:test"
import { formatPowerTooltip, powerChange } from "./power-tooltip.ts"

test("format hover values and compare full-precision powers", () => {
  assert.deepEqual([6, 86.0368, 52.8157, 87.6379, -0.001].map(formatPowerTooltip),
    ["6.00", "86.04", "52.82", "87.64", "0.00"])
  assert.deepEqual(powerChange(86.0368, 87.6379), { text: "-1.83", color: "var(--app-warning)" })
  assert.equal(powerChange(0.104, 0.1)?.text, "+4.00")
  assert.equal(powerChange(1, 1)?.color, "inherit")
})

test("only changes strictly outside ±3% turn red, even when displayed as 3.00%", () => {
  assert.deepEqual(powerChange(10.3, 10), { text: "+3.00", color: "var(--app-success)" })
  assert.deepEqual(powerChange(9.7, 10), { text: "-3.00", color: "var(--app-warning)" })
  for (const power of [10.3001, 9.6999, 0]) {
    assert.equal(powerChange(power, 10)?.color, "var(--app-danger)")
  }
})

test("omit unavailable or invalid comparisons", () => {
  for (const reference of [undefined, null, 0, -1, Infinity, NaN]) {
    assert.equal(powerChange(1, reference), null)
  }
  assert.equal(powerChange(NaN, 1), null)
})
