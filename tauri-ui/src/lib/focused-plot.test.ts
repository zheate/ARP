import test from "node:test"
import assert from "node:assert/strict"
import { type DataDetail, type DataPoint, type SpectrumSeries } from "./data-browser.ts"
import { currentPlotData, focusedSpectrumData, measurementTicks, nearestMeasurement, verticalTicks } from "./focused-plot.ts"
import { verticalRange } from "./report-ranges.ts"

const run = (...pairs: [number, number | null][]) => ({
  points: pairs.map(([currentA, powerW], rowId) => ({ currentA, powerW, rowId }) as DataPoint),
}) as DataDetail

test("select the nearest measured column on an irregular scan and preserve repeated row identity", () => {
  const detail = run([10, 8], [2, 0], [10, 4], [11, 12], [12, null], [NaN, 15])
  const { traces, bounds, stops } = currentPlotData([detail], "powerW")
  assert.deepEqual(traces[0], [[2, 0, 1], [10, 8, 0], [10, 4, 2], [11, 12, 3], [12, "-", 4]])
  assert.deepEqual(bounds.auto, [2, 12])
  assert.equal(nearestMeasurement(stops, bounds.auto, 5.99, 8)?.rowId, 1)
  assert.equal(nearestMeasurement(stops, bounds.auto, 6.01, 3.99)?.rowId, 2)
  assert.equal(nearestMeasurement(stops, bounds.auto, 10.01, 8)?.rowId, 0)
  assert.equal(nearestMeasurement(stops, bounds.auto, 11.9, 0)?.rowId, 4)
  assert.equal(nearestMeasurement(stops, [4, 8], 5, 6), undefined)
})

test("comparison honors six-decimal current groups without rewriting or interpolating native data", () => {
  const records = [run([2.00000001, 1], [10, 9]), run([2, 4], [8, 7], [10, 12], [10, 13])]
  const { traces, bounds, stops } = currentPlotData(records, "powerW")
  assert.deepEqual(stops.map(s => s.currentA), [2, 8, 10])
  assert.deepEqual(nearestMeasurement(stops, bounds.auto, 7.5, 2), { currentA: 8 })
  assert.deepEqual(traces[0], [[2.00000001, 1, 0], [10, 9, 1]])
  assert.deepEqual(traces[1], [[2, 4, 0], [8, 7, 1], [10, 12, 2], [10, 13, 3]])
  const subset = currentPlotData([...records, run([2, 0], [8, 6])], "powerW")
  assert.equal(subset.stops[subset.endIndex].currentA, 2)
})

test("crowded axes keep the selected tick while leaving all measured points selectable", () => {
  const { stops, bounds } = currentPlotData([run([2, 4], [2, 5], [2.000001, 6], [2.000002, 7], [15, 18])], "powerW")
  assert.deepEqual(measurementTicks(stops, bounds.auto, 2.000001, 206, 12), [2.000001, 15])
  assert.equal(nearestMeasurement(stops, bounds.auto, 2.000002, 6)?.rowId, 3)
  const single = currentPlotData([run([12, 0])], "powerW")
  assert.ok(single.bounds.auto[0] < 12 && single.bounds.auto[1] > 12)
})

test("spectrum uses every finite native sample, aligns missing records, and preserves distant secondary peaks", () => {
  const wavelengthNm = Array.from({ length: 1001 }, (_, i) => 970 + i / 50)
  const scan = (peak: number, height: number): SpectrumSeries => ({
    wavelengthNm, intensity: wavelengthNm.map(x => height * Math.exp(-.5 * ((x - peak) / .25) ** 2)),
    currentA: 16, peakWavelengthNm: peak, maxIntensity: height,
  })
  const a = scan(976.02, 26052.494496194344)
  const b = scan(976.34, 24190.221638385272)
  const { traces, bounds } = focusedSpectrumData([a, null, b])
  assert.deepEqual(bounds.auto, [974, 978])
  assert.deepEqual(bounds.full, [970, 990])
  assert.deepEqual(traces[1], [])
  for (const [trace, sample] of [[traces[0], a], [traces[2], b]] as const) {
    assert.equal(trace.length, sample.wavelengthNm.length)
    trace.forEach(([x, y], i) => {
      assert.equal(x, sample.wavelengthNm[i])
      assert.equal(y, sample.intensity[i])
    })
  }
  assert.deepEqual(verticalTicks(verticalRange(traces, bounds.auto, "spectrum"), 4).ticks, [0, 10000, 20000, 30000])
  assert.deepEqual(verticalTicks([-18, 98], 4).ticks, [0, 50, 100])
  assert.ok(focusedSpectrumData([a, scan(988, .5)]).bounds.auto[1] > 988)
})
