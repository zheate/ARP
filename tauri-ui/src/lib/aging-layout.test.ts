import test from "node:test"
import assert from "node:assert/strict"
import type { AgingLane, AgingSnapshot } from "./aging-lanes.ts"
import { agingLayout, agingPollDelay } from "./aging-layout.ts"

function lane(number: number): AgingLane {
  const snapshot = {
    configuration: { powerSupplyKind: "az", azVoltageV: 12, azAddress: number },
    devices: { powerSupply: { connected: false, outputEnabled: false }, powerMeter: { running: false } },
    safety: { shutdown: { requested: false, confirmed: false } },
    automaticTest: { state: "idle" }, voltageSent: null, trend: [],
  } as unknown as AgingSnapshot
  return { number, snapshot, fault: "", pending: false }
}

const visible = (lanes: AgingLane[], selected: number[]) =>
  agingLayout(lanes, selected).filter(item => item.shown).map(item => item.lane.number)

test("the layout follows station IDs in physical order and falls back to all available stations", () => {
  const lanes = [1, 2, 3, 4].map(lane)
  assert.deepEqual(visible(lanes, []), [1, 2, 3, 4])
  assert.deepEqual(visible(lanes, [4]), [4])
  assert.deepEqual(visible(lanes, [4, 2]), [2, 4])
  assert.deepEqual(visible(lanes, [4, 1, 3]), [1, 3, 4])
  assert.deepEqual(visible(lanes.slice(0, 2), [4]), [1, 2])
  assert.deepEqual(visible([], [1]), [])
})

test("aging starts only after ramp, current confirmation and initial settling", () => {
  const station = lane(1)
  const snap = station.snapshot!
  const status = () => agingLayout([station], [1])[0].state.text
  snap.automaticTest.state = "setting_current"
  assert.equal(status(), "升流中")
  snap.automaticTest.state = "waiting_voltage"
  assert.equal(status(), "升流中")
  snap.settling = true
  assert.equal(status(), "首点稳定中")
  snap.communicationFault = "通信中断"
  assert.equal(status(), "通信异常")
  snap.communicationFault = ""
  snap.settling = false
  snap.automaticTest.currentDwellElapsedS = 0
  assert.equal(status(), "老化中")
})

test("active, paused and ramping down stations override the selection until safely stopped", () => {
  const lanes = [1, 2].map(lane)
  const selected = [1]
  const snap = lanes[1].snapshot!
  for (const state of ["waiting_voltage", "paused", "ramping_down"]) {
    Object.assign(snap.automaticTest, { state })
    assert.deepEqual(visible(lanes, selected), [1, 2])
    assert.equal(agingLayout(lanes, selected)[1].state.locked, true)
  }
  Object.assign(snap.automaticTest, { state: "completed", terminalOutcome: "succeeded" })
  assert.deepEqual(visible(lanes, selected), [1, 2])
  snap.safety.shutdown.confirmed = true
  assert.deepEqual(visible(lanes, selected), [1])
  snap.automaticTest.exportStatus = "failed"
  assert.deepEqual(visible(lanes, selected), [1, 2])
  assert.deepEqual(selected, [1])
})

test("pending commands, lost workers, uncertain output and device faults cannot be hidden", () => {
  const other = lane(2)
  const snap = other.snapshot!
  const shown = () => visible([lane(1), other], [1])
  other.pending = true
  assert.deepEqual(shown(), [1, 2])
  other.pending = false
  snap.devices.powerSupply.connected = true
  for (const outputEnabled of [true, null, undefined]) {
    snap.devices.powerSupply.outputEnabled = outputEnabled
    assert.deepEqual(shown(), [1, 2])
  }
  snap.devices.powerSupply.outputEnabled = false
  assert.deepEqual(shown(), [1])
  snap.safety.shutdown.requested = true
  assert.deepEqual(shown(), [1, 2])
  snap.safety.shutdown.confirmed = true
  snap.devices.powerMeter.state = "error"
  assert.deepEqual(shown(), [1, 2])
  other.snapshot = null
  assert.deepEqual(shown(), [1])
  other.fault = "工位启动失败"
  assert.deepEqual(shown(), [1, 2])
})

test("only four confirmed idle stations without live acquisition poll slowly", () => {
  const idle = [1, 2, 3].map(lane)
  const station = lane(4)
  const delay = () => agingPollDelay([...idle, station])
  assert.equal(agingPollDelay(idle), 400)
  assert.equal(delay(), 2000)
  const snap = station.snapshot!
  for (const patch of [
    { pending: true }, { fault: "offline" }, { snapshot: null },
  ]) assert.equal(agingPollDelay([...idle, { ...station, ...patch }]), 400)
  for (const state of ["waiting_voltage", "ramping_down", "paused", "completed"]) {
    Object.assign(snap.automaticTest, { state })
    assert.equal(delay(), 400)
  }
  snap.automaticTest.state = "idle"
  snap.devices.powerMeter.running = true
  assert.equal(delay(), 400)
  snap.devices.powerMeter.running = false
  snap.devices.powerSupply.detecting = true
  assert.equal(delay(), 400)
  snap.devices.powerSupply.detecting = false
  snap.safety.shutdown.requested = true
  assert.equal(delay(), 400)
  snap.safety.shutdown.confirmed = true
  assert.equal(delay(), 2000)
})
