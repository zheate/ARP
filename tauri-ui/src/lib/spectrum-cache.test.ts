import assert from "node:assert/strict"
import test from "node:test"
import { SpectrumCache } from "./spectrum-cache.ts"
import { demoDataRequest } from "./data-browser-demo.ts"
import type { DataDetail } from "./data-browser.ts"

function detail(current?: number) {
  return demoDataRequest("dataBrowser.inspect", {
    recordId: "demo:record-1", includeSpectra: true, spectrumCurrent: current,
  }) as DataDetail
}

test("single-current and full records remain separate; missing currents stay empty", () => {
  const single = detail(2)
  const full = detail()
  assert.equal(full.spectra?.length, 10)
  assert.deepEqual(single.spectra, full.spectra?.slice(0, 1))
  assert.deepEqual(detail(3).spectra, [])
  const cache = new SpectrumCache()
  cache.set("2", single)
  assert.equal(cache.get("all"), undefined)
  cache.set("all", full)
  assert.equal(cache.get("2"), single)
})

test("the byte budget evicts the least recently used curves and skips oversized records", () => {
  const cache = new SpectrumCache(501 * 2 * 8 * 2)
  const first = detail(2)
  cache.set("2", first)
  cache.set("4", detail(4))
  assert.equal(cache.get("2"), first)
  cache.set("6", detail(6))
  assert.equal(cache.get("4"), undefined)
  cache.set("all", detail())
  assert.equal(cache.get("all"), undefined)
  assert.equal(cache.get("2"), first)
  assert.ok(cache.get("6"))
})

test("clearing a page releases both single and full curves and restores the whole byte budget", () => {
  const cache = new SpectrumCache(501 * 2 * 8 * 11)
  const full = detail()
  const single = detail(2)
  cache.set("one", single)
  cache.set("all", full)
  cache.clear()
  assert.equal(cache.get("one"), undefined)
  assert.equal(cache.get("all"), undefined)
  cache.set("new-full", full)
  cache.set("new-single", single)
  assert.equal(cache.get("new-full"), full)
  assert.equal(cache.get("new-single"), single)
})
