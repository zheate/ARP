import test from "node:test"
import assert from "node:assert/strict"
import { agingMetrics, durationClock, type AgingSnapshot } from "./aging-lanes.ts"

function sample() {
  return {
    configuration: { agingSchedule: { durationMs: 28800000 } },
    automaticTest: { state: "waiting_voltage", currentDwellElapsedS: 18720.98 },
    safety: { shutdown: { requested: false, confirmed: false } },
    devices: { powerMeter: { ready: true, quality: "live", powerW: 82.36 } },
    trend: [[0, 82.71], [18000, 82.37]],
  } as unknown as AgingSnapshot
}

test("aging uses unrounded baseline, ignores stale data and does not divide by zero", () => {
  const s = sample()
  const m = agingMetrics(s)
  assert.equal(m.decay?.toFixed(2), "0.42")
  assert.equal(durationClock(m.remaining), "02:48:00")
  assert.equal(durationClock(18000000), "5000:00:00")
  s.devices.powerMeter.quality = "stale"
  assert.equal(agingMetrics(s).power, null)
  s.devices.powerMeter.quality = "live"
  s.trend[0][1] = 0
  assert.equal(agingMetrics(s).decay, null)
})

test("finished lane keeps the final recorded sample and separately reports shutdown uncertainty", () => {
  const s = sample()
  Object.assign(s.automaticTest, { state: "completed", terminalOutcome: "succeeded" })
  s.devices.powerMeter.powerW = 0
  assert.equal(agingMetrics(s).power, 82.37)
  s.safety.shutdown.requested = true
  assert.equal(agingMetrics(s).fault, true)
})
