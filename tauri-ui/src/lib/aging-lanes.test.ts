import test from "node:test"
import assert from "node:assert/strict"
import { formatPowerChange } from "./power-tooltip.ts"
import { agingMetrics, agingRampFields, agingTrend, agingVoltage, durationClock, type AgingSnapshot } from "./aging-lanes.ts"
import { agingInputTime, agingSummary, agingUnits, settleUnits, type AgingSchedule } from "./aging.ts"

test("aging ramps respect the start current, device range, precision and shutdown timing", () => {
  const config = { powerSupplyKind: "ch341", initialCurrentA: 1, targetCurrentA: 1, currentStepA: 0.01,
    rampDownStepA: 5, rampDownIntervalS: 1.1 } as AgingSnapshot["configuration"]
  const invalid = (patch: Partial<typeof config>) =>
    agingRampFields({ ...config, ...patch }, 20).filter(field => field.error).map(field => field.key)
  assert.deepEqual(invalid({}), [])
  assert.deepEqual(invalid({ initialCurrentA: 1.01 }), ["initialCurrentA"])
  assert.deepEqual(invalid({ initialCurrentA: 0, currentStepA: 0.001, rampDownStepA: 21 }),
    ["initialCurrentA", "currentStepA", "rampDownStepA"])
  assert.deepEqual(invalid({ rampDownIntervalS: 1.09 }), ["rampDownIntervalS"])
  assert.deepEqual(invalid({ powerSupplyKind: "az", rampDownIntervalS: 0 }), [])
  assert.deepEqual(invalid({ rampDownIntervalS: NaN }), ["rampDownIntervalS"])
  for (const powerSupplyKind of ["tdk", "az", "ru", "xfr", "cotek", "ch341"] as const) {
    const fields = agingRampFields({ ...config, powerSupplyKind }, 20)
    assert.deepEqual(fields.map(field => [field.value, field.locked]), powerSupplyKind === "ch341"
      ? [[1, false], [0.01, false], [5, false], [1.1, false]]
      : [[0.5, true], [0.5, true], [0.5, true], [0.2, true]])
  }
  assert.equal(agingRampFields({ ...config, powerSupplyKind: "az", targetCurrentA: 0.23 })[0].value, 0.23)
})

test("time inputs retain millisecond precision across seconds, minutes, hours and days", () => {
  assert.equal(agingInputTime(90_000, "s"), 90)
  assert.equal(agingInputTime(90_000, "min"), 1.5)
  assert.equal(agingInputTime(28_800_000, "min"), 480)
  assert.equal(agingInputTime(129_600_000, "d"), 1.5)
  assert.equal(agingInputTime(900_000, "h"), 0.25)
  for (const ms of [0, 1, 500, 30_000, 60_000, 300_000, 28_800_000, 18_000_000_001]) {
    for (const unit of ["s", "min", "h", "d"] as const) {
      const displayed = agingInputTime(ms, unit)
      assert.equal(Math.round(displayed * settleUnits[unit].ms), ms)
    }
  }
})

function sample() {
  return {
    configuration: { agingSchedule: { durationMs: 28800000 } },
    automaticTest: { state: "waiting_voltage", currentDwellElapsedS: 18720.98 },
    safety: { shutdown: { requested: false, confirmed: false } },
    devices: { powerMeter: { ready: true, quality: "live", powerW: 82.36 } },
    trend: [[0, 82.71], [18000, 82.37]],
  } as unknown as AgingSnapshot
}

const threeMinutes: AgingSchedule = { durationMs: 180_000, intervalMs: 60_000, durationUnit: "min", intervalUnit: "min" }

test("settling is optional and does not alter the aging duration, record count or interval", () => {
  const plan = (settleMs?: number) => agingSummary({ agingSchedule: { ...threeMinutes, settleMs }, agingRecordMinutes: "" })
  for (const ms of [undefined, 0, 12500, 300000]) {
    assert.equal(plan(ms).count, 3)
    assert.equal(plan(ms).error, "")
  }
  for (const ms of [-1, 0.1, NaN, Infinity, 2 ** 53]) assert.match(plan(ms).error, /首点稳定时长/)
  const s = sample()
  s.configuration.agingSchedule = plan(12500).schedule
  s.automaticTest.currentDwellElapsedS = null
  s.trend = []
  assert.equal(agingMetrics(s).elapsed, 0)
  assert.equal(agingMetrics(s).remaining, 180)
})

test("the aging plot and power change use timed records without a zero-minute record", () => {
  const s = sample()
  s.configuration.agingSchedule = threeMinutes
  s.automaticTest.currentDwellElapsedS = 72
  s.devices.powerMeter.powerW = 11.34
  s.trend = [[0, 12], [60, 11.31857]]
  const chart = agingTrend(threeMinutes, s.trend)
  for (const width of [218, 1450]) {
    assert.deepEqual(chart.xTicks(width).map(chart.xValueFormatter), ["1 min"])
  }
  assert.deepEqual(chart.data, [{ elapsedMs: 60_000, powerW: 11.31857 }])
  assert.equal(agingMetrics(s).changePercent, 0)
  assert.equal(agingSummary(s.configuration).count, 3)
  assert.deepEqual(agingTrend(threeMinutes, s.trend.slice(0, 1)).data, [])
  assert.deepEqual(agingTrend(threeMinutes, [...s.trend, [72, 11.34]]).data, chart.data)
  s.trend.push([120, 11.31], [180, 11.28])
  const finished = agingTrend(threeMinutes, s.trend)
  assert.deepEqual(finished.data.map(p => p.elapsedMs), [60_000, 120_000, 180_000])
  assert.deepEqual(finished.xTicks(800).map(finished.xValueFormatter), ["1 min", "2 min", "3 min"])
  assert.ok(finished.xDomain[1] > chart.xDomain[1])
  assert.deepEqual(s.trend[0], [0, 12])
})

test("the minute axis leaves fractional samples and their exact hover times intact", () => {
  const schedule = { ...threeMinutes, durationMs: 500 * 60000, intervalMs: 6000 }
  const samples: AgingSnapshot["trend"] = Array.from({ length: 65 }, (_, i) => [(i + 1) * 6, 29.42])
  const plot = agingTrend(schedule, samples)
  assert.deepEqual(plot.xTicks(700).map(plot.xValueFormatter), ["1 min", "2 min", "3 min", "4 min", "5 min", "6 min"])
  assert.equal(plot.data.length, 65)
  assert.equal(plot.xValueFormatter(plot.data[64].elapsedMs), "6.5 min")
  assert.deepEqual(agingTrend(schedule, samples.slice(0, 9)).xTicks(700), [])
  assert.deepEqual(agingTrend(schedule, samples.slice(0, 10)).xTicks(700), [60000])
  assert.ok(plot.xTicks(220).every(t => t % 60000 === 0))
  const reduced = agingTrend(schedule, samples.filter((_, i) => i % 2 === 0))
  assert.deepEqual(reduced.xTicks(700), plot.xTicks(700))
})

test("a fractional end stays on the curve without a fractional tick", () => {
  const short = agingTrend({ ...threeMinutes, durationMs: 150_000 }, [[0, 1], [60, 2], [120, 3], [150, 4]])
  assert.deepEqual(short.xTicks(800).map(short.xValueFormatter), ["1 min", "2 min"])
  assert.deepEqual(short.data.map(p => p.elapsedMs), [60_000, 120_000, 150_000])
  const only = agingTrend({ ...threeMinutes, durationMs: 30_000 }, [[0, 1], [30, 1]])
  assert.deepEqual(only.xTicks(240), [])
  assert.equal((only.xDomain[0] + only.xDomain[1]) / 2, 30_000)
  assert.equal(only.data.length, 1)
})

test("aging axes change units only after the last recorded time passes each threshold", () => {
  const schedule = { ...threeMinutes, durationMs: 5 * agingUnits.d.ms }
  for (const [minutes, label] of [[59, "59 min"], [60, "60 min"], [61, "1 h"], [1440, "24 h"],
    [1441, "1 d"], [4320, "3 d"]] as const) {
    const chart = agingTrend(schedule, [[60, 10], [minutes * 60, 11]])
    const labels = chart.xTicks(800).map(chart.xValueFormatter)
    assert.equal(labels[labels.length - 1], label)
    assert.equal(chart.data[1].elapsedMs, minutes * 60_000)
  }
})

test("long aging runs label a bounded subset of whole hours within the recorded range", () => {
  const durationMs = 5000 * 3_600_000
  const intervalMs = 300_000
  const schedule = { ...threeMinutes, durationMs, intervalMs, durationUnit: "h" as const }
  assert.deepEqual(agingTrend(schedule, []).xTicks(800), [])
  const records: AgingSnapshot["trend"] = Array.from({ length: 101 }, (_, i) => [(i + 1) * 300, 20])
  const chart = agingTrend(schedule, records)
  const ticks = chart.xTicks(840)
  assert.ok(ticks.length < 20 && ticks.length > chart.xTicks(230).length)
  assert.equal(ticks[0], agingUnits.h.ms)
  assert.equal(ticks[ticks.length - 1], 8 * agingUnits.h.ms)
  assert.ok(ticks.every(t => t > 0 && t % intervalMs === 0))
})

test("a 6000-interval chart keeps every supplied reading at its recorded time", () => {
  const schedule = { ...threeMinutes, durationMs: 6000 * 60_000 }
  const records: AgingSnapshot["trend"] = Array.from({ length: 6001 }, (_, i) => [i * 60, 10 + i / 100_000])
  const chart = agingTrend(schedule, records)
  assert.equal(chart.data.length, 6000)
  assert.ok(chart.data.every(({ elapsedMs, powerW }, i) => elapsedMs === (i + 1) * 60_000 && powerW === records[i + 1][1]))
  assert.ok(chart.xTicks(1600).length <= 7)
  const sparse = agingTrend(schedule, [records[0], records[11], records[6000]])
  assert.deepEqual(sparse.data.map(p => p.elapsedMs), [660_000, 360_000_000])
  assert.deepEqual(sparse.xTicks(800).map(sparse.xValueFormatter), ["1 d", "2 d", "3 d", "4 d"])
})

test("power change follows recorded power, independent of initial, live and shutdown readings", () => {
  const s = sample()
  s.trend = [[0, 3.2704]]
  s.devices.powerMeter.powerW = 45.8878
  assert.equal(agingMetrics(s).changePercent, null)
  s.trend.push([6, 46.0922])
  assert.equal(agingMetrics(s).changePercent, 0)
  s.trend.push([12, 46.0922], [18, 46.3988])
  const m = agingMetrics(s)
  assert.equal(m.changePercent, (46.3988 - 46.0922) / 46.0922 * 100)
  assert.equal(durationClock(m.remaining, true), "2小时48分钟")
  assert.equal(durationClock(18000000), "208天8小时")
  s.devices.powerMeter.quality = "stale"
  assert.equal(agingMetrics(s).power, null)
  assert.equal(agingMetrics(s).changePercent, m.changePercent)
  s.trend.push([24, 45.8878])
  assert.equal(agingMetrics(s).changePercent?.toFixed(2), "-0.44")
  s.automaticTest.state = "completed"
  assert.equal(agingMetrics(s).changePercent?.toFixed(2), "-0.44")
  s.trend[1][1] = 0
  assert.equal(agingMetrics(s).changePercent, null)
})

test("aging displays increases with a plus sign and suppresses signed zero", () => {
  const s = sample()
  for (const [latest, expected] of [[46.9098, "+1.77"], [45.8878, "-0.44"], [46.0922, "0.00"],
    [46.0921, "0.00"], [46.0923, "0.00"]] as const) {
    s.trend = [[6, 46.0922], [300, latest]]
    const { changePercent } = agingMetrics(s)
    assert.notEqual(changePercent, null)
    assert.equal(formatPowerChange(changePercent!), expected)
  }
})

test("finished lane keeps the final recorded sample and separately reports shutdown uncertainty", () => {
  const s = sample()
  Object.assign(s.automaticTest, { state: "completed", terminalOutcome: "succeeded" })
  s.devices.powerMeter.powerW = 0
  assert.equal(agingMetrics(s).power, 82.37)
  s.safety.shutdown.requested = true
  assert.equal(agingMetrics(s).fault, true)
})

test("aging clocks show whole minutes without losing the progress fraction", () => {
  const s = sample()
  s.configuration.agingSchedule = { ...threeMinutes, durationMs: 300000 }
  s.automaticTest.currentDwellElapsedS = 262.45
  const m = agingMetrics(s)
  assert.equal(m.elapsed, 262.45)
  assert.equal(durationClock(m.elapsed), "4分钟")
  assert.equal(durationClock(m.remaining, true), "1分钟")
  assert.equal(durationClock(60, true), "1分钟")
  assert.equal(durationClock(0, true), "0分钟")
})

test("aging durations use minutes as the smallest display unit", () => {
  const day = 86_400
  assert.equal(durationClock(day - 1), "23小时59分钟")
  assert.equal(durationClock(day - 1, true), "23小时59分钟")
  assert.equal(durationClock(3599, true), "1小时")
  assert.equal(durationClock(45), "0分钟")
  assert.equal(durationClock(59.9), "0分钟")
  assert.equal(durationClock(60), "1分钟")
  assert.equal(durationClock(0.1, true), "1分钟")
  assert.equal(durationClock(1000 * 3600), "41天16小时")
  assert.equal(durationClock(day), "1天")
  assert.equal(durationClock(30 * day - 1), "29天23小时59分钟")
  assert.equal(durationClock(30 * day), "30天")
  assert.equal(durationClock(32 * day + 3 * 3600 + 240), "32天3小时4分钟")
})

function voltageStation() {
  const s = sample()
  Object.assign(s.configuration, { powerSupplyKind: "az", azResource: "ASRL11::INSTR", azAddress: 1, azBaudRate: 9600, azVoltageV: 12.345 })
  s.devices.powerSupply = { label: "格平", state: "connected", detail: "", connected: true, outputEnabled: false }
  s.voltageSent = null
  return s
}

test("saving voltage does not apply it and changing address or disconnecting invalidates readiness", () => {
  const s = voltageStation()
  const config = s.configuration
  assert.equal(agingVoltage(s, config)?.ready, false)
  assert.equal(agingVoltage(s, config)?.canSend, true)
  s.voltageSent = 12.345
  assert.equal(agingVoltage(s, config)?.ready, true)
  for (const change of [{ azVoltageV: 12.346 }, { azAddress: 2 }, { azResource: "ASRL8::INSTR" }, { azBaudRate: 4800 }]) {
    assert.equal(agingVoltage(s, { ...config, ...change })?.ready, false)
  }
  s.devices.powerSupply.connected = false
  assert.equal(agingVoltage(s, config)?.ready, false)
  assert.equal(agingVoltage(s, config)?.canSend, false)
})

test("AZ rejects invalid setpoints, keeps three decimals and never enables output at zero", () => {
  const s = voltageStation()
  const set = (azVoltageV: number) => agingVoltage(s, { ...s.configuration, azVoltageV })
  for (const n of [NaN, Infinity, -1, 250.001, 5.1234]) assert.equal(set(n)?.canSend, false)
  for (const n of [0.001, 1.234, 250]) assert.equal(set(n)?.canSend, true)
  s.voltageSent = 0
  assert.equal(set(0)?.ready, false)
})

test("a live or unconfirmed output locks voltage editing, and CH341 has no voltage command", () => {
  const s = voltageStation()
  for (const outputEnabled of [true, null]) {
    s.devices.powerSupply.outputEnabled = outputEnabled
    assert.equal(agingVoltage(s, s.configuration)?.canSend, false)
  }
  s.devices.powerSupply.outputEnabled = false
  s.safety.shutdown.requested = true
  assert.equal(agingVoltage(s, s.configuration)?.canSend, false)
  assert.equal(agingVoltage(s, { ...s.configuration, powerSupplyKind: "ch341" }), null)
  s.safety.shutdown.confirmed = true
  assert.equal(agingVoltage(s, { ...s.configuration, powerSupplyKind: "tdk", tdkVoltageV: 18 })?.voltageKey, "tdkVoltageV")
})
