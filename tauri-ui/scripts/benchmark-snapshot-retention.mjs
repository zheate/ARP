// node --expose-gc scripts/benchmark-snapshot-retention.mjs [tauri-ui source directory]
// Accelerated decode/merge only. No native bridge, rendering, clocks or devices.
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { build } from "esbuild"

if (!global.gc) throw new Error("Run with node --expose-gc")
const root = fileURLToPath(new URL("..", import.meta.url))
const source = resolve(process.argv[2] ?? root)
const bundle = await build({
  entryPoints: [resolve(source, "src/lib/backend.ts")],
  tsconfig: resolve(source, "tsconfig.json"),
  nodePaths: [resolve(root, "node_modules")],
  bundle: true, write: false, platform: "node", format: "esm",
})
const { mergeBackendSnapshot, decodeBackendSnapshotPatch } = await import(
  "data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].text).toString("base64")
)
const { snapshot } = JSON.parse(readFileSync(new URL("../../tests/fixtures/bridge-contract.json", import.meta.url)))
const frames = 36000, pixels = 8192, history = 600
const heapMiB = []
let current = null
let grid
const started = performance.now()
for (let frame = 0; frame < frames; frame++) {
  const gridRevision = 1 + Math.floor(frame / 3000)
  const changed = frame % 3000 === 0
  if (changed) grid = Array.from({ length: pixels }, (_, i) => 965 + i * 0.003 + gridRevision * 0.00001)
  const intensity = new Array(pixels)
  for (let i = 0; i < pixels; i++) intensity[i] = frame * 0.75 + i / 37
  const first = Math.max(0, frame + 1 - history)
  const patch = decodeBackendSnapshotPatch({
    ...snapshot,
    seriesRevisions: { power: frame, pd: frame, spectrum: frame, stable: 0, aging: 0, spectrumGrid: gridRevision },
    measurements: { spectrum: { gridRevision, intensity, ...(changed && { wavelengthNm: grid }) } },
    pd: { state: "running" },
    seriesPatches: {
      power: { startX: first / 10, points: [{ elapsedS: frame / 10, powerW: frame / 31 }] },
      pd: { startX: first / 10, points: [{ elapsedS: frame / 10, value: frame / 41 }] },
    },
  })
  current = mergeBackendSnapshot(current, patch)
  const { spectrum, power } = current.measurements
  assert.equal(spectrum.gridRevision, gridRevision)
  assert.equal(spectrum.wavelengthNm.length, pixels)
  assert.equal(spectrum.intensity.length, pixels)
  for (let i = 0; i < pixels; i++) {
    if (spectrum.wavelengthNm[i] !== 965 + i * 0.003 + gridRevision * 0.00001 ||
        spectrum.intensity[i] !== frame * 0.75 + i / 37) throw new Error(`Spectrum mismatch at ${frame}, ${i}`)
  }
  assert.equal(power.length, frame + 1 - first)
  assert.equal(current.pd.points.length, power.length)
  for (let i = 0; i < power.length; i++) {
    const n = first + i
    const pd = current.pd.points[i]
    if (power[i].elapsedS !== n / 10 || power[i].powerW !== n / 31 ||
        pd.elapsedS !== n / 10 || pd.value !== n / 41) throw new Error(`Series mismatch at ${frame}, ${i}`)
  }
  if ((frame + 1) % 6000 === 0) {
    global.gc()
    heapMiB.push(+(process.memoryUsage().heapUsed / 1048576).toFixed(3))
  }
}
console.log(JSON.stringify({ frames, pixels, history, heapMiB, elapsedMs: Math.round(performance.now() - started) }))
