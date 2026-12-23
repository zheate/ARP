import type { AppConfiguration, DeviceIdentity, DeviceSnapshot } from "./backend.ts"
import { mergeAuthoritativePowerMeterConfiguration } from "./power-meter-configuration.ts"
import { serialPowerSupply } from "./power-supply.ts"

export function identityFor(device: DeviceSnapshot | undefined, resource: string, kind?: string, address?: number) {
  return device?.identities?.find(item => item.resource === resource && (!kind || kind === item.kind)
    && (item.kind !== "az" || item.address === address || (item.remembered && !item.address)))
}

export function azPortLabel(device: DeviceSnapshot | undefined, resource: string) {
  const count = device?.identities?.filter(row => row.kind === "az" && row.resource === resource && !row.remembered).length
  const port = resource.replace(/^ASRL(\d+)::INSTR$/i, "COM$1")
  return count ? port + " · " + count + " 台" : port
}

export function resourceLabel(row: DeviceIdentity | undefined, fallback: string) {
  if (!row) return fallback
  const port = row.resource.replace(/^ASRL(\d+)::INSTR$/i, "COM$1")
  const model = fallback.split("|")[0].trim()
  const label = row.kind === "ch341" ? (row.name ? row.name + " · " + model : model)
    : [row.name || (model === row.resource ? "" : model), port, row.serial && "SN " + row.serial].filter(Boolean).join(" · ")
  return row.conflict ? "身份重复 · " + label : label
}

// A scan can finish while an unrelated form field is dirty. Do not put a
// missing device back into the draft or replace an explicit local selection.
export function mergeDiscoveredDevices(current: AppConfiguration, previous: AppConfiguration, saved: AppConfiguration) {
  let result = current
  const kind = saved.powerSupplyKind
  const field = serialPowerSupply(kind)?.resourceKey ?? "ch341SelectedLocationPath"
  const matchingParameters = kind === "ch341"
    || (kind === "tdk" && current.tdkBaudRate === saved.tdkBaudRate)
    || (kind === "ru" && current.ruAddress === saved.ruAddress && current.ruBaudRate === saved.ruBaudRate)
    || (kind === "az" && current.azAddress === previous.azAddress && current.azBaudRate === saved.azBaudRate)
    || (kind === "cotek" && current.cotekAddress === saved.cotekAddress)
    || (kind === "xfr" && current.xfrBaudRate === saved.xfrBaudRate)
  if (current.powerSupplyKind === kind && matchingParameters
    && current[field] === previous[field]) {
    if (kind === "az" && current.azAddress !== saved.azAddress) {
      result = { ...result, azResource: saved.azResource, azAddress: saved.azAddress }
    } else if (saved[field] !== current[field]) {
      result = { ...result, [field]: saved[field] }
    }
  }
  if (current.powerMeterResource === previous.powerMeterResource
    && (saved.powerMeterResource !== current.powerMeterResource || saved.powerMeterSerialNumber !== previous.powerMeterSerialNumber)) {
    result = mergeAuthoritativePowerMeterConfiguration({ ...result, powerMeterResource: saved.powerMeterResource }, saved)
  }
  return result
}
