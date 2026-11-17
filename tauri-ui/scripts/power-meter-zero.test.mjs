import assert from "node:assert/strict"
import { createRequire } from "node:module"
import { fileURLToPath } from "node:url"
import test from "node:test"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { build } from "esbuild"

const root = fileURLToPath(new URL("..", import.meta.url))
const built = await build({
  stdin: { contents: 'export { PowerMeterZeroStatus } from "./src/features/devices/power-meter-zero-status"; export { sameDeviceSnapshot } from "./src/features/shared/snapshot-equality";', resolveDir: root },
  tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, platform: "node", format: "cjs",
  external: ["react", "react-dom", "react-dom/*"],
})
const module = { exports: {} }
new Function("require", "module", "exports", built.outputFiles[0].text)(createRequire(import.meta.url), module, module.exports)
const { PowerMeterZeroStatus, sameDeviceSnapshot } = module.exports
const zero = { mode: "software", enabled: true, offsetW: -0.000125, serialNumber: "222483", wavelengthNm: 974 }

test("both views can explain the signed raw-watt baseline and restart lifetime", () => {
  const markup = renderToStaticMarkup(createElement(PowerMeterZeroStatus, { driver: "laserpoint", meter: { relativeZero: zero } }))
  assert.match(markup, /软件相对调零：已启用/)
  assert.match(markup, /-0.000125 W/)
  assert.match(markup, /重启清除/)
  assert.equal(renderToStaticMarkup(createElement(PowerMeterZeroStatus, { driver: "caihuang" })), "")
})

test("memoized operator views refresh on zero enable, replacement, cancel and raw changes", () => {
  const previous = { relativeZero: zero, rawPowerW: 1 }
  assert.equal(sameDeviceSnapshot(previous, structuredClone(previous)), true)
  for (const next of [
    { ...previous, relativeZero: { ...zero, enabled: false, offsetW: 0 } },
    { ...previous, relativeZero: { ...zero, offsetW: 0.25 } },
    { ...previous, rawPowerW: 2 },
  ]) assert.equal(sameDeviceSnapshot(previous, next), false)
})

test("summary presentation keeps the signed baseline and restart warning visible", () => {
  const markup = renderToStaticMarkup(createElement(PowerMeterZeroStatus, { driver: "laserpoint", meter: { relativeZero: zero }, presentation: "summary" }))
  assert.match(markup, /role="status"/)
  assert.match(markup, /已启用/)
  assert.match(markup, /基线 -0.000125 W · 重启清除/)
  const cancelled = renderToStaticMarkup(createElement(PowerMeterZeroStatus, { driver: "laserpoint", meter: { relativeZero: { ...zero, enabled: false } }, presentation: "summary" }))
  assert.match(cancelled, /未启用/)
  assert.doesNotMatch(cancelled, /-0.000125/)
})
