import assert from "node:assert/strict"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { build } from "esbuild"

const root = fileURLToPath(new URL("..", import.meta.url))
const bundled = await build({
  stdin: { contents: `
    export { AutomaticIntegrationStatus } from "./src/features/automatic/integration-status";
    export { AutomaticPage } from "./src/features/automatic/page";
    export { sameAutomaticTestState } from "./src/features/shared/snapshot-equality";
    export { automaticRunProgress } from "./src/lib/automatic-presentation";
    export { DEMO_SNAPSHOT } from "./src/lib/demo-snapshot";
  `, resolveDir: root },
  tsconfig: `${root}/tsconfig.json`, bundle: true, write: false, format: "cjs", platform: "node",
  loader: { ".css": "empty" }, external: ["react", "react-dom", "react-dom/*"],
})
const module = { exports: {} }
new Function("require", "module", "exports", bundled.outputFiles[0].text)(createRequire(import.meta.url), module, module.exports)
const { AutomaticIntegrationStatus, AutomaticPage, sameAutomaticTestState, automaticRunProgress, DEMO_SNAPSHOT } = module.exports
const locked = {
  stage: "locked", integrationTimeUs: 22_312, peakCounts: 89_348, peakPercent: 89.348,
  inRange: true, targetLowPercent: 80, targetHighPercent: 90, adjustmentCount: 0,
}
const render = (integration) => renderToStaticMarkup(createElement(AutomaticIntegrationStatus, { integration }))

test("shows paired exposure, precise peak ratio, verdict and target", () => {
  const html = render(locked)
  for (const text of ["22,312", "μs", "89.35", "已达标", "80%～90%", "固定采集"]) assert.ok(html.includes(text), text)
})

test("adjustment and missing samples never claim a valid exposure", () => {
  const adjusting = render({ ...locked, stage: "adjusting", peakPercent: 100, inRange: false, adjustmentCount: 4 })
  assert.ok(adjusting.includes("调整中 · 第 4 次"))
  assert.ok(adjusting.includes(">未达标<"))
  const waiting = render({ ...locked, stage: "waiting_power", peakPercent: null, inRange: null })
  assert.ok(waiting.includes("等待功率稳定"))
  assert.ok(waiting.includes("待采样"))
  assert.ok(!waiting.includes(">已达标<"))
  assert.ok(render({ ...locked, peakPercent: 0, inRange: false }).includes("0.00"))
})

test("failure, pause and completed point use explicit text", () => {
  assert.ok(render({ ...locked, stage: "failed", inRange: false }).includes("调整失败"))
  assert.ok(render({ ...locked, stage: "paused" }).includes("已暂停"))
  assert.ok(render({ ...locked, stage: "completed" }).includes("末点已完成"))
})

test("memo comparison includes telemetry without a new spectrum revision", () => {
  const auto = { ...DEMO_SNAPSHOT.automaticTest, integration: locked }
  for (const [key, value] of Object.entries({ stage: "adjusting", integrationTimeUs: 20_000, peakCounts: 40_000, peakPercent: 40, inRange: false, targetLowPercent: 75, targetHighPercent: 95, adjustmentCount: 4 })) {
    assert.equal(sameAutomaticTestState(auto, { ...auto, integration: { ...locked, [key]: value } }), false, key)
  }
  assert.equal(sameAutomaticTestState(auto, { ...auto, integration: { ...locked } }), true)
})

test("actual automatic page renders the status and reports the correct phase", () => {
  const snapshot = structuredClone(DEMO_SNAPSHOT)
  snapshot.devices.spectrometer.running = true
  snapshot.automaticTest.state = "waiting_stable"
  snapshot.automaticTest.integration = { ...locked, stage: "adjusting", inRange: false }
  const noop = () => {}
  const html = renderToStaticMarkup(createElement(AutomaticPage, {
    snapshot, config: snapshot.configuration, testScripts: snapshot.testScripts,
    active: true, controlsLocked: true, pending: false, update: noop, run: noop,
    saveConfiguration: noop, onScriptSelect: noop,
  }))
  assert.ok(html.includes('aria-label="自动积分状态"'))
  assert.ok(html.includes("89.35"))
  assert.equal(automaticRunProgress(snapshot.automaticTest).stage, "自动积分中")
})
