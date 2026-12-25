import assert from "node:assert/strict"
import test from "node:test"
import { reportTraces } from "./report-traces.ts"
import { spectrumChartRows, type SpectrumSeries } from "./data-browser.ts"

test("report overlays retain each native wavelength, repeated samples and full intensity precision", () => {
  const scans: SpectrumSeries[] = [2, 8, 13].map((currentA, index) => {
    const wavelengthNm = Array.from({ length: 4096 + index }, (_, i) =>
      970 + (i === 251 ? 250 : i) * (0.00125 + index * 0.000012345))
    const intensity = wavelengthNm.map((_, i) => i === 251 ? 65534.999999 : Math.sin(i) * currentA)
    return { wavelengthNm, intensity, currentA, peakWavelengthNm: wavelengthNm[251], maxIntensity: intensity[251] }
  })
  const rows = spectrumChartRows(scans)
  const keys = scans.map((_, index) => "series" + index)
  const traces = reportTraces(rows, "wavelengthNm", keys)
  scans.forEach((scan, index) => {
    const trace = traces.get(keys[index])!
    assert.equal(trace.length, scan.wavelengthNm.length)
    trace.forEach(([x, y, source], i) => {
      assert.equal(x, scan.wavelengthNm[i])
      assert.equal(y, scan.intensity[i])
      assert.equal(y, rows[source][keys[index]])
    })
  })
})

test("gaps, repeated currents and calculated fits stay distinct from the measured series", () => {
  const traces = reportTraces([
    { x: 1, measured: 0, fit: null },
    { x: 2, measured: 5, fit: 5.1 },
    { x: 2, measured: 5.2, fit: 5.1 },
    { x: 3, measured: null, fit: 8.1 },
    { x: 4, measured: 11, fit: null },
  ], "x", ["measured", "fit"])
  assert.deepEqual(traces.get("measured"), [[1,0,0],[2,5,1],[2,5.2,2],[3,"-",3],[4,11,4]])
  assert.deepEqual(traces.get("fit"), [[1,"-",0],[2,5.1,1],[2,5.1,2],[3,8.1,3],[4,"-",4]])
})
