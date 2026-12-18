import assert from "node:assert/strict"
import test from "node:test"
import { powerDisplayRows } from "./power-display.ts"

test("only the plotted values use the latest five samples", () => {
  const rows = [0, 0, 0, 0, 10, 10, 10, 10, 10].map((powerW, elapsedS) => Object.freeze({ elapsedS, powerW }))
  assert.equal(powerDisplayRows(rows, false), rows)
  const plotted = powerDisplayRows(rows, true)
  assert.deepEqual(plotted.map(row => row.displayPowerW), [0, 0, 0, 0, 2, 4, 6, 8, 10])
  assert.deepEqual(plotted.map(({ elapsedS, powerW }) => ({ elapsedS, powerW })), rows)
})

test("partial windows restart after gaps and clock resets", () => {
  const rows = [1, 3, null, 7, NaN, 9, 11].map((powerW, elapsedS) => ({ powerW, elapsedS }))
  rows.push({ elapsedS: 0, powerW: 2 })
  assert.deepEqual(powerDisplayRows(rows, true).map(row => row.displayPowerW), [1, 2, null, 7, null, 9, 10, 2])
})
