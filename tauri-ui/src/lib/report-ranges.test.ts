import test from "node:test"
import assert from "node:assert/strict"
import { currentTicks, horizontalRange, moveRange, spectrumRange, verticalRange } from "./report-ranges.ts"

const scan = (center: number, height: number, width = .3) =>
  Array.from({ length: 8601 }, (_, i) => {
    const x = 700 + i * .05
    return [x, height * Math.exp(-.5 * ((x - center) / width) ** 2)] as const
  })

test("a four-point scan occupies the plot with readable current ticks and power headroom", () => {
  const series = [[[1.5, 4.5], [2, 13], [2.5, 21], [3, 29.15]]] as const
  const { auto } = horizontalRange([...series], false)
  assert.ok(auto[0] > 1.3 && auto[0] < 1.5 && auto[1] > 3 && auto[1] < 3.2)
  assert.deepEqual(currentTicks([...series], auto, 350), [1.5, 2, 2.5, 3])
  const [min, max] = verticalRange([...series], auto, "power")
  assert.equal(min, 0)
  assert.ok(Math.abs(max - 29.15 * 1.1) < 1e-10)
})

test("all records and fits contribute; missing history endpoints do not expand the axes", () => {
  const lines = [[[1.5, 976.1], [3, 976.3]], [[1, 975.9], [3.5, 976.5]]] as const
  const { auto } = horizontalRange([...lines], false)
  const [low, high] = verticalRange([...lines], auto, "metric")
  assert.ok(auto[0] < 1 && auto[1] > 3.5)
  assert.ok(low < 975.9 && low > 975 && high > 976.5 && high < 977)
  const history = horizontalRange([[[0, "-"], [120000, 1], [150000, 2], [999999, "-"]]], true)
  assert.ok(history.auto[0] > 110000 && history.auto[1] < 160000)
})

test("a narrow peak on a wide grid shows its half height and preserves negative dark noise", () => {
  const spectrum = scan(976, 6500)
  const result = spectrumRange([spectrum])
  assert.deepEqual(result.full, [700, 1130])
  assert.deepEqual(result.auto, [971, 981])
  assert.ok(result.peak?.half)
  assert.ok(Math.abs(result.peak.half[1] - result.peak.half[0] - .3 * 2.35482) < .003)
  const noisy = spectrum.map(([x,y], i) => [x, y + 10 * Math.sin(i)] as const)
  const focus = spectrumRange([noisy])
  const [min, max] = verticalRange([noisy], focus.auto, "spectrum")
  assert.ok(min < -10 && min > -200 && max > 6500 && max < 7500)
  assert.equal(noisy.length, 8601)
})

test("peak windows include weak overlays, significant secondary peaks and broad signal shoulders", () => {
  const a = scan(976, 6500), b = scan(991, 100)
  assert.deepEqual(spectrumRange([a,b]).auto, [971,996])
  assert.equal(spectrumRange([a,b]).peak, undefined)
  const dual = a.map(([x,y],i) => [x, y + b[i][1] * 8] as const)
  assert.ok(spectrumRange([dual]).auto[1] > 991)
  const broad = spectrumRange([scan(976, 1, 6)])
  assert.ok(broad.auto[0] < 964 && broad.auto[1] > 988)
  const flat = spectrumRange([[[700, 0], [1130, 0]]])
  assert.deepEqual(flat.auto, flat.full)
  assert.equal(flat.peak, undefined)
})

test("zoom rescales visible line segments, handles singletons and clamps panning", () => {
  const line = [[0, 0], [10, 10], [20, 1000]] as const
  const [low, high] = verticalRange([line], [3, 4], "metric")
  assert.ok(low < 3 && high > 4 && high < 5)
  for (const bounds of [horizontalRange([[[3, 5]]], false).auto, horizontalRange([[[123456, 3]]], true).auto,
    spectrumRange([[[976, 1]]]).auto, verticalRange([[[0, 1], [1, 1]]], [0,1], "metric")]) {
    assert.ok(bounds.every(Number.isFinite) && bounds[1] > bounds[0])
  }
  assert.deepEqual(moveRange([700, 1130], 1128, 10), [1120, 1130])
  assert.deepEqual(moveRange([700, 1130], 650, 10), [700, 710])
  assert.deepEqual(moveRange([700, 1130], 650, 500), [700, 1130])
})
