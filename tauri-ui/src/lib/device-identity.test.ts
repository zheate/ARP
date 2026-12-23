import assert from "node:assert/strict"
import test from "node:test"
import type { AppConfiguration, DeviceIdentity, DeviceSnapshot } from "./backend.ts"
import { azPortLabel, identityFor, mergeDiscoveredDevices, resourceLabel } from "./device-identity.ts"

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

test("AZ identities and draft selections distinguish two addresses on one port", () => {
  const resource = "ASRL11::INSTR"
  const device = { identities: [1, 2].map(address => ({
    resource, address, kind: "az", name: "", serial: "SN" + address, key: "az:sn:SN" + address, port: "",
  })) } as DeviceSnapshot
  assert.equal(azPortLabel(device, resource), "COM11 · 2 台")
  assert.equal(identityFor(device, resource, "az", 2)?.serial, "SN2")
  assert.equal(identityFor(device, resource, "az", 3), undefined)
  assert.equal(identityFor(device, resource, "az"), undefined)
  const previous = { ...prior, powerSupplyKind: "az" as const, azResource: resource, azBaudRate: 9600, azAddress: 1 }
  const saved = { ...previous, azAddress: 2 }
  const draft = { ...previous, sn: "draft" }
  assert.deepEqual(mergeDiscoveredDevices(draft, previous, saved), { ...draft, azAddress: 2 })
  const changed = { ...draft, azAddress: 3 }
  assert.equal(mergeDiscoveredDevices(changed, previous, saved), changed)
})
