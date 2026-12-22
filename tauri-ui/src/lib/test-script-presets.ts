import { AZ_MAX_CURRENT_A, COTEK_MAX_CURRENT_A } from "./power-supply.ts"
import type { AppConfiguration } from "./backend.ts"

export const scriptParameterKeys = [
  "selectedScriptId", "initialCurrentA", "targetCurrentA", "currentStepA",
  "currentPlanMode", "customCurrentPoints", "pointTimeoutS", "rampDownStepA",
  "rampDownIntervalS",
] as const

export type ScriptParameters = Pick<AppConfiguration, typeof scriptParameterKeys[number]> & Pick<AppConfiguration, "agingSchedule"> & { agingRecordMinutes?: string }
export interface TestScriptPreset {
  id: string
  name: string
  parameters: ScriptParameters
}

export function captureScriptParameters(config: ScriptParameters): ScriptParameters {
  const parameters: ScriptParameters = Object.fromEntries(scriptParameterKeys.map((key) => [key,
    key === "customCurrentPoints" ? config.customCurrentPoints.map((point) => ({ ...point })) : config[key],
  ])) as Pick<AppConfiguration, typeof scriptParameterKeys[number]>
  if (config.selectedScriptId === "timed-aging") {
    if (config.agingSchedule) parameters.agingSchedule = { ...config.agingSchedule }
    else parameters.agingRecordMinutes = config.agingRecordMinutes
  }
  return parameters
}

export function scriptPresetChanged(config: AppConfiguration, preset: TestScriptPreset): boolean {
  return JSON.stringify(captureScriptParameters(config)) !== JSON.stringify(captureScriptParameters(preset.parameters))
}

export function scriptPresetCompatible(config: AppConfiguration, preset: TestScriptPreset): boolean {
  const p = preset.parameters
  if (p.selectedScriptId === "aging" && config.powerSupplyKind !== "ch341") return false
  if (config.powerSupplyKind === "cotek" || config.powerSupplyKind === "az") {
    const maximum = config.powerSupplyKind === "az" ? AZ_MAX_CURRENT_A : COTEK_MAX_CURRENT_A
    const currents = [p.initialCurrentA, p.targetCurrentA]
    if (p.currentPlanMode === "custom") currents.push(...p.customCurrentPoints.map(point => point.currentA))
    if (config.powerSupplyKind === "az") {
      currents.push(p.currentStepA, p.rampDownStepA)
      return currents.every(value => value >= 0 && value <= maximum && Number(value.toFixed(2)) === value)
    }
    return currents.every(value => value <= maximum)
  }
  return config.powerSupplyKind !== "ch341" || (
    [p.initialCurrentA, p.targetCurrentA, p.currentStepA, p.rampDownStepA, ...p.customCurrentPoints.map((point) => point.currentA)]
      .every((value) => value <= 20)
  )
}

export function applyScriptPreset(config: AppConfiguration, preset: TestScriptPreset): AppConfiguration {
  const parameters = captureScriptParameters(preset.parameters)
  if (parameters.selectedScriptId === "timed-aging") {
    parameters.agingSchedule ??= null
    parameters.agingRecordMinutes ??= ""
  }
  return { ...config, ...parameters, selectedScriptPresetId: preset.id }
}

export function removeScriptPreset(config: AppConfiguration, presetId: string): AppConfiguration {
  if (!presetId || !config.testScriptPresets?.some((preset) => preset.id === presetId)) {
    throw new Error("只能删除已保存的自定义脚本")
  }
  if (config.selectedScriptPresetId !== presetId) throw new Error("所选脚本已改变，请重新确认删除")
  return {
    ...config,
    selectedScriptPresetId: "",
    testScriptPresets: config.testScriptPresets.filter((preset) => preset.id !== presetId),
  }
}
