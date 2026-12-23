import { applyTestScript, BUILTIN_TEST_SCRIPT_OPTIONS, configurationPayload, configurationsEqual, emptyConfig, type UpdateConfig } from "@/features/configuration/model"
import type { AppConfiguration, BackendSnapshot } from "@/lib/backend"
import { mergeDiscoveredDevices } from "@/lib/device-identity"
import { ConfigurationDraft } from "@/lib/configuration-draft"
import { mergeAuthoritativePowerMeterConfiguration } from "@/lib/power-meter-configuration"
import { applyScriptPreset, captureScriptParameters, removeScriptPreset, scriptPresetCompatible } from "@/lib/test-script-presets"
import { useCallback, useEffect, useRef, useSyncExternalStore } from "react"

type Configure = (method: "app.configure", params: Record<string, unknown>) => Promise<BackendSnapshot>

export function useConfigurationEditor(snapshot: BackendSnapshot | null, operational: boolean, command: Configure) {
  const storeRef = useRef<ConfigurationDraft<AppConfiguration> | null>(null)
  if (!storeRef.current) storeRef.current = new ConfigurationDraft(emptyConfig, configurationsEqual)
  const store = storeRef.current
  const state = useSyncExternalStore(store.subscribe, store.getSnapshot)
  const flight = useRef<Promise<void> | null>(null)
  const observed = useRef<{ runtimeId?: string; config: AppConfiguration } | null>(null)
  const deletionAllowed = useRef(false)
  deletionAllowed.current = operational && Boolean(snapshot && ["idle", "completed"].includes(snapshot.automaticTest.state))

  useEffect(() => {
    const saved = snapshot?.configuration
    if (!saved) return
    const runtimeId = snapshot.backend.runtimeId
    const previous = observed.current
    const current = store.getSnapshot().value
    observed.current = { runtimeId, config: saved }
    if (previous && previous.runtimeId === runtimeId) {
      const merged = mergeDiscoveredDevices(current, previous.config, saved)
      if (merged !== current) store.mergeAuthoritative(() => merged)
    }
    store.hydrate(saved)
  }, [snapshot?.backend.runtimeId, snapshot?.configuration, state.dirty, store])

  const saveConfiguration = useCallback((patch?: Partial<AppConfiguration>): Promise<void> => {
    // A dialog patch belongs to this request only. Failed saves must not
    // leak it into the next command's automatic configuration sync.
    if (patch && flight.current) return Promise.reject(new Error("配置正在保存，请稍后重试"))
    if (flight.current) return flight.current
    if (!operational) return Promise.resolve()
    const { revision, value } = store.getSnapshot()
    const current = patch ? { ...value, ...patch } : value
    const configuration = current.selectedScriptPresetId ? {
      ...current,
      testScriptPresets: (current.testScriptPresets ?? []).map((preset) => preset.id === current.selectedScriptPresetId
        ? { ...preset, parameters: captureScriptParameters(current) } : preset),
    } : current
    const pending = command("app.configure", configurationPayload(configuration)).then((saved) => {
      store.acknowledge(revision, saved.configuration ?? configuration)
    }).finally(() => { flight.current = null })
    flight.current = pending
    return pending
  }, [command, operational, store])

  const createTestScript = useCallback(async (name: string) => {
    if (!operational) throw new Error("当前无法保存脚本，请检查后端连接和软件授权")
    await flight.current
    const { value: current, revision } = store.getSnapshot()
    const presets = current.testScriptPresets ?? []
    const normalizedName = name.trim()
    if (!normalizedName || normalizedName.length > 60) throw new Error("脚本名称不能为空或超过 60 个字符")
    if ([...presets, ...(snapshot?.testScripts ?? BUILTIN_TEST_SCRIPT_OPTIONS)].some((item) => item.name.toLocaleLowerCase() === normalizedName.toLocaleLowerCase())) {
      throw new Error("已有同名脚本，请换一个名称")
    }
    const preset = { id: `preset-${crypto.randomUUID()}`, name: normalizedName, parameters: captureScriptParameters(current) }
    const next = { ...current, testScriptPresets: [...presets, preset], selectedScriptPresetId: preset.id }
    const saved = await command("app.configure", configurationPayload(next))
    store.acknowledge(revision, saved.configuration ?? next)
  }, [command, operational, snapshot?.testScripts, store])

  const update: UpdateConfig = useCallback((key, value) => {
    store.edit({ ...store.getSnapshot().value, [key]: value })
  }, [store])

  const deleteTestScript = useCallback((presetId: string): Promise<void> => {
    if (!deletionAllowed.current) return Promise.reject(new Error("当前无法删除脚本，请在测试结束且软件就绪后重试"))
    if (flight.current) return Promise.reject(new Error("配置正在保存，请稍后重试"))
    const { value: current, revision } = store.getSnapshot()
    let next: AppConfiguration
    try { next = removeScriptPreset(current, presetId) }
    catch (reason) { return Promise.reject(reason) }
    const pending = command("app.configure", configurationPayload(next)).then((saved) => {
      store.acknowledge(revision, saved.configuration ?? next)
    }).finally(() => { flight.current = null })
    flight.current = pending
    return pending
  }, [command, store])

  const selectTestScript = useCallback((scriptId: string) => {
    const current = store.getSnapshot().value
    const preset = current.testScriptPresets?.find((item) => item.id === scriptId)
    const script = (snapshot?.testScripts ?? BUILTIN_TEST_SCRIPT_OPTIONS).find((item) => item.id === scriptId)
    if (preset ? !scriptPresetCompatible(current, preset) : !script) return
    store.edit(preset ? applyScriptPreset(current, preset) : { ...applyTestScript(current, script!), selectedScriptPresetId: "" })
  }, [snapshot?.testScripts, store])

  const acceptCommand = useCallback((method: string, result: BackendSnapshot) => {
    if (method.startsWith("powerMeter.profile.") && result.configuration) {
      store.mergeAuthoritative((current) => mergeAuthoritativePowerMeterConfiguration(current, result.configuration!))
    }
    if (method === "automatic.start") store.accept(store.getSnapshot().value)
  }, [store])
  const current = useCallback(() => store.getSnapshot(), [store])
  const waitForSave = useCallback(async () => { await flight.current }, [])
  const accept = useCallback((patch: Partial<AppConfiguration>) => store.accept({ ...store.getSnapshot().value, ...patch }), [store])
  return { config: state.value, dirty: state.dirty, current, waitForSave, accept, acceptCommand, saveConfiguration, createTestScript, deleteTestScript, update, selectTestScript }
}
