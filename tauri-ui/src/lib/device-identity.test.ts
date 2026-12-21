import assert from "node:assert/strict"
import test from "node:test"
import type { AppConfiguration, DeviceIdentity } from "./backend.ts"
import { mergeDiscoveredDevices, resourceLabel } from "./device-identity.ts"

const prior = {
  powerSupplyKind: "tdk", tdkBaudRate: 115200, tdkResource: "ASRL9::INSTR",
  powerMeterResource: "ASRL15::INSTR", powerMeterSerialNumber: "22080605", sn: "before",
} as AppConfiguration

test("display only the short identity without changing the resource or raw probe record", () => {
  const row: DeviceIdentity = { resource: prior.powerMeterResource, key: "caihuang:sn:22080605",
    name: "1号功率计", serial: "22080605", kind: "caihuang", port: "" }
  const full = "Caihuang CHLP-P | ASRL15::INSTR | HIN NAME:W500-CA-40 SN:22080605 CAL:2022-08-13"
  assert.equal(resourceLabel(row, full), "1号功率计 · COM15 · SN 22080605")
  assert.equal(resourceLabel({ ...row, name: "" }, full), "Caihuang CHLP-P · COM15 · SN 22080605")
  assert.equal(resourceLabel(undefined, full), full)
  assert.equal(row.resource, "ASRL15::INSTR")
})

test("discovery clears missing resources and follows a probe without losing unsaved inputs", () => {
  const saved = { ...prior, tdkResource: "", powerMeterResource: "ASRL7::INSTR", softwareGain: 1.24 }
  const merged = mergeDiscoveredDevices({ ...prior, sn: "draft" }, prior, saved)
  assert.equal(merged.tdkResource, "")
  assert.equal(merged.powerMeterResource, "ASRL7::INSTR")
  assert.equal(merged.softwareGain, 1.24)
  assert.equal(merged.sn, "draft")
})

test("late scan results do not replace a new local device or changed connection parameters", () => {
  const saved = { ...prior, tdkResource: "", powerMeterResource: "" }
  const current = { ...prior, tdkBaudRate: 9600, powerMeterResource: "ASRL6::INSTR" }
  assert.equal(mergeDiscoveredDevices(current, prior, saved), current)
})
