import assert from "node:assert/strict"
import test from "node:test"
import type { AppConfiguration } from "./backend.ts"
import { applyScriptPreset, captureScriptParameters, removeScriptPreset, scriptPresetChanged, scriptPresetCompatible } from "./test-script-presets.ts"

const config = {
  sn: "keep-sn", tdkResource: "keep-port", setCurrentA: 0, powerSupplyKind: "tdk",
  selectedScriptId: "hold-points", currentPlanMode: "custom", initialCurrentA: 4,
  targetCurrentA: 36, currentStepA: 2, pointTimeoutS: 120, rampDownStepA: 0.5,
  rampDownIntervalS: 0.5, customCurrentPoints: [{ currentA: 10, dwellS: 30 }],
} as AppConfiguration

test("recall restores all script parameters, preserves hardware and sample identity, and isolates point edits", () => {
  const preset = { id: "preset-one", name: "36 A", parameters: captureScriptParameters(config) }
  const restored = applyScriptPreset({ ...config, sn: "new-sn", initialCurrentA: 1, pointTimeoutS: 99 }, preset)
  assert.equal(restored.sn, "new-sn")
  assert.equal(restored.tdkResource, "keep-port")
  assert.equal(restored.setCurrentA, 0)
  assert.equal(restored.initialCurrentA, 4)
  assert.equal(restored.pointTimeoutS, 120)
  assert.equal(restored.selectedScriptId, "hold-points")
  assert.equal(scriptPresetChanged(restored, preset), false)
  restored.customCurrentPoints[0].dwellS = 60
  assert.equal(preset.parameters.customCurrentPoints[0].dwellS, 30)
  assert.equal(scriptPresetChanged(restored, preset), true)
})

test("interval presets recall separate units without inheriting a previous list", () => {
  const agingSchedule = { durationMs: 18_000_000_000, intervalMs: 300000, durationUnit: "h", intervalUnit: "min" } as const
  const parameters = captureScriptParameters({ ...config, selectedScriptId: "timed-aging", agingSchedule })
  const preset = { id: "preset-long", name: "5000 h", parameters }
  const restored = applyScriptPreset({ ...config, agingRecordMinutes: "0, 1, 10" }, preset)
  assert.deepEqual(restored.agingSchedule, agingSchedule)
  assert.equal(restored.agingRecordMinutes, "")
  assert.equal(scriptPresetChanged(restored, preset), false)
  const legacy = captureScriptParameters({ ...config, selectedScriptId: "timed-aging", agingRecordMinutes: "1, 4" })
  assert.equal(applyScriptPreset(restored, { ...preset, parameters: legacy }).agingSchedule, null)
})

test("timed aging preserves custom minutes across supplies and isolates non-aging presets", () => {
  const timed = { ...config, selectedScriptId: "timed-aging", currentPlanMode: "range" as const,
    targetCurrentA: 12, agingRecordMinutes: "0, 1.5, 60" }
  const preset = { id: "preset-aging", name: "1 h", parameters: captureScriptParameters(timed) }
  for (const powerSupplyKind of ["ch341", "tdk", "xfr", "ru", "cotek", "az"] as const) {
    const current = { ...config, powerSupplyKind }
    assert.ok(scriptPresetCompatible(current, preset))
    const restored = applyScriptPreset(current, preset)
    assert.equal(restored.agingRecordMinutes, timed.agingRecordMinutes)
    assert.equal(restored.powerSupplyKind, powerSupplyKind)
    assert.ok(scriptPresetChanged({ ...restored, agingRecordMinutes: "10" }, preset))
  }
  assert.equal(captureScriptParameters(config).agingRecordMinutes, undefined)
})

test("script selection prevents incompatible currents and AU on TDK", () => {
  const preset = { id: "preset-one", name: "36 A", parameters: captureScriptParameters(config) }
  assert.equal(scriptPresetCompatible(config, preset), true)
  assert.equal(scriptPresetCompatible({ ...config, powerSupplyKind: "ch341" }, preset), false)
  const aging = { ...preset, parameters: { ...preset.parameters, selectedScriptId: "aging", targetCurrentA: 20 } }
  assert.equal(scriptPresetCompatible(config, aging), false)
  assert.equal(scriptPresetCompatible({ ...config, powerSupplyKind: "ch341" }, aging), true)
})

test("AZ3000-250 allows rated current but rejects excess custom points", () => {
  const az = { ...config, powerSupplyKind: "az" as const }
  const preset = { id: "az-plan", name: "test", parameters: captureScriptParameters(config) }
  assert.equal(scriptPresetCompatible(az, preset), false)
  preset.parameters.targetCurrentA = 12
  assert.equal(scriptPresetCompatible(az, preset), true)
  preset.parameters.customCurrentPoints[0].currentA = 12.001
  assert.equal(scriptPresetCompatible(az, preset), false)
})

test("COTEK checks both the range and the enabled hold points against 15 A", () => {
  const cotek = { ...config, powerSupplyKind: "cotek" as const }
  const preset = { id: "cotek-plan", name: "test", parameters: captureScriptParameters(config) }
  assert.equal(scriptPresetCompatible(cotek, preset), false)
  preset.parameters.targetCurrentA = 15
  assert.equal(scriptPresetCompatible(cotek, preset), true)
  preset.parameters.customCurrentPoints[0].currentA = 15.01
  assert.equal(scriptPresetCompatible(cotek, preset), false)
})

test("RU preset recall preserves its independent serial configuration and excludes AU", () => {
  const ru = { ...config, powerSupplyKind: "ru" as const, ruResource: "ASRL8::INSTR", ruBaudRate: 19200, ruAddress: 3, ruVoltageV: 24 }
  const preset = { id: "ru-plan", name: "RU plan", parameters: captureScriptParameters(config) }
  const restored = applyScriptPreset(ru, preset)
  assert.equal(restored.ruResource, "ASRL8::INSTR")
  assert.equal(restored.ruBaudRate, 19200)
  assert.equal(restored.ruAddress, 3)
  assert.equal(restored.ruVoltageV, 24)
  assert.equal(scriptPresetCompatible(ru, preset), true)
  assert.equal(scriptPresetCompatible(ru, { ...preset, parameters: { ...preset.parameters, selectedScriptId: "aging" } }), false)
})

test("deletion removes only the selected preset and preserves current parameters, hardware and sample", () => {
  const selected = { id: "preset-one", name: "36 A", parameters: captureScriptParameters(config) }
  const other = { ...selected, id: "preset-two", name: "Other" }
  const current = { ...config, selectedScriptPresetId: selected.id, testScriptPresets: [selected, other] }
  const next = removeScriptPreset(current, selected.id)
  assert.deepEqual(next, { ...current, selectedScriptPresetId: "", testScriptPresets: [other] })
  assert.equal(current.testScriptPresets.length, 2)
  assert.equal(next.selectedScriptId, "hold-points")
  assert.equal(removeScriptPreset({ ...current, testScriptPresets: [selected] }, selected.id).testScriptPresets?.length, 0)
})

test("deletion rejects builtins, missing presets and a changed selection", () => {
  const preset = { id: "preset-one", name: "36 A", parameters: captureScriptParameters(config) }
  const current = { ...config, selectedScriptPresetId: preset.id, testScriptPresets: [preset] }
  for (const id of ["", "standard", "preset-missing"]) assert.throws(() => removeScriptPreset(current, id), /只能删除/)
  assert.throws(() => removeScriptPreset({ ...current, selectedScriptPresetId: "" }, preset.id), /已改变/)
})
