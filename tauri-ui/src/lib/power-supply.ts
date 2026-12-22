import type { AppConfiguration } from "./backend"

export const TDK_BAUD_RATES = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]
export const XFR_BAUD_RATES = [75, 150, 300, 600, 1200, 2400, 4800, 9600]
export const XFR_MAX_VOLTAGE_V = 150

export const AZ_BAUD_RATES = [4800, 9600, 19200, 38400, 115200]
export const AZ_MAX_CURRENT_A = 12
export const AZ_MAX_VOLTAGE_V = 250
export const COTEK_MAX_CURRENT_A = 15
export const COTEK_MAX_VOLTAGE_V = 200

export const serialPowerSupplies = {
  az: { model: "格平 AZ3000-250", optionLabel: "格平 AZ3000-250 (RS-485)", resourceKey: "azResource", voltageKey: "azVoltageV", confirmedShutdown: true },
  cotek: { model: "COTEK AEK-3000-200", optionLabel: "COTEK AEK-3000-200 (RS-485)", resourceKey: "cotekResource", voltageKey: "cotekVoltageV", confirmedShutdown: true },
  tdk: { model: "TDK", optionLabel: "TDK RS232", resourceKey: "tdkResource", voltageKey: "tdkVoltageV", confirmedShutdown: false },
  ru: { model: "VARIED RU", optionLabel: "VARIED RU RS232", resourceKey: "ruResource", voltageKey: "ruVoltageV", confirmedShutdown: true },
  xfr: { model: "Sorensen XFR 150-18", optionLabel: "Sorensen XFR 150-18 (RS-232)", resourceKey: "xfrResource", voltageKey: "xfrVoltageV", confirmedShutdown: true },
} as const

export function serialPowerSupply(kind: AppConfiguration["powerSupplyKind"]) {
  return kind === "ch341" ? null : serialPowerSupplies[kind]
}
