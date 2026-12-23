import { AzAddressList } from "./az-address-list"
import { DeviceResourceRow } from "./device-resource-row"
import { azPortLabel, identityFor, resourceLabel } from "@/lib/device-identity"
import { agingSummary, agingTime, agingUnits, serialAgingRamp, serialAgingRampHint, type AgingSchedule, type AgingUnit } from "@/lib/aging"
import { busyInteraction } from "@/components/busy-interaction"
import { PowerMeterZeroStatus } from "./power-meter-zero-status"
import { PowerMeterMonitor } from "./power-meter-monitor"
import { ControlRow, ControlGrid, ParameterControl } from "@/components/control-layout"
import type { CommandName } from "@/lib/command-contract"
import { DeviceDetectButton } from "@/components/device-detect-button"
import { DialogPortal } from "@/components/dialog-portal"
import { Field } from "@/components/field"
import { NativeSelect } from "@/components/native-select"
import { SpectrometerSettingsForm, spectrumSettingsError } from "./spectrometer-settings"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { BUILTIN_TEST_SCRIPT_OPTIONS, UpdateConfig, applyTestScript } from "@/features/configuration/model"
import { NumberField, NumberInput, RunCommand, StatusDot, formatDuration, formatNumber, formatTrimmedNumber } from "@/features/shared/controls"
import { type AppConfiguration, type BackendSnapshot, type DeviceIdentity, type DeviceSnapshot, type PowerMeterCoefficientLibrary, type PowerMeterCoefficientRevision } from "@/lib/backend"
import { powerMeterCoefficientLibraryForResource, powerMeterIdentityForResource, powerMeterResourceValue } from "@/lib/power-meter-resource"
import { AZ_BAUD_RATES, AZ_MAX_CURRENT_A, AZ_MAX_VOLTAGE_V, COTEK_MAX_CURRENT_A, COTEK_MAX_VOLTAGE_V, serialPowerSupplies, serialPowerSupply, TDK_BAUD_RATES, XFR_BAUD_RATES, XFR_MAX_VOLTAGE_V } from "@/lib/power-supply"
import { AudioWaveform, ChevronRight, Copy, Ellipsis, Gauge, History, Pencil, Play, Plus, Power, RotateCcw, Save, Settings, SlidersHorizontal, Square, Trash2, X, Zap, type LucideIcon } from "lucide-react"
import { DropdownMenu, Switch, Tooltip } from "radix-ui"
import { memo, type ReactNode, useEffect, useId, useLayoutEffect, useRef, useState } from "react"

export const I2C_CURRENT_LIMIT_A = 20

export function LpowerOutputControls({ disabled, shutdownUnconfirmed, outputEnabled, onChange }: {
  disabled: boolean
  shutdownUnconfirmed: boolean
  outputEnabled?: boolean | null
  onChange: (enabled: boolean) => Promise<unknown>
}) {
  const [switching, setSwitching] = useState<boolean | null>(null)
  const busy = useRef(false)
  const switchOutput = async (enabled: boolean) => {
    if (busy.current) return
    busy.current = true
    setSwitching(enabled)
    try {
      await onChange(enabled)
    } finally {
      busy.current = false
      setSwitching(null)
    }
  }
  return <>
    <Button aria-busy={switching === true} disabled={disabled || switching !== null || outputEnabled === true || shutdownUnconfirmed} onClick={() => void switchOutput(true)} variant="outline">{switching === true ? "开启中…" : "开启输出"}</Button>
    <Button aria-busy={switching === false} disabled={disabled || switching !== null || (outputEnabled === false && !shutdownUnconfirmed)} onClick={() => void switchOutput(false)} variant="destructive">{switching === false ? "关闭中…" : "关闭输出"}</Button>
  </>
}

export const MAX_CUSTOM_CURRENT_POINTS = 50

export function Ch341PortSelector({
  config,
  snapshot,
  active,
  pending,
  layout = "stacked",
  update,
  onRefresh,
  run,
}: {
  config: AppConfiguration
  snapshot: BackendSnapshot | null
  active: boolean
  pending: boolean
  layout?: "stacked" | "inline"
  update: UpdateConfig
  run: RunCommand
  onRefresh: () => void | Promise<unknown>
}) {
  const psu = snapshot?.devices?.powerSupply
  const isConnected = Boolean(psu?.connected && config.powerSupplyKind === "ch341")
  const detecting = Boolean(psu?.detecting)
  const ch341 = psu?.ch341
  const discoveryState = ch341?.discoveryState ?? "not_scanned"
  const ports = ch341?.ports ?? []

  const selectedLoc = config.ch341SelectedLocationPath || ""
  const currentPort = ports.find((p) => p.locationPath === selectedLoc)

  const handleSelectPort = (loc: string) => {
    update("ch341SelectedLocationPath", loc)
  }

  return (
    <div className="flex flex-col gap-2">
      <Field label="CH341 设备" layout={layout}>
        <DeviceResourceRow key={selectedLoc} device="powerSupply" row={identityFor(psu, selectedLoc, "ch341")} missing={psu?.missingAlias}
          disabled={!active || pending || detecting || isConnected || !currentPort} run={run}>
          <NativeSelect
            disabled={!active || pending || detecting || isConnected}
            value={currentPort ? selectedLoc : ""}
            onChange={handleSelectPort}
          >
            {discoveryState === "not_scanned" && <option value="">请先点击识别 CH341</option>}
            {discoveryState === "empty" && <option value="">未检测到 CH341 设备</option>}
            {discoveryState === "error" && <option value="">扫描失败：{ch341?.error || "驱动异常"}</option>}
            {discoveryState === "ready" && ports.length === 0 && <option value="">无可用端口</option>}
            {discoveryState === "ready" && !currentPort && <option value="">请选择 CH341 设备</option>}
            {ports.map((port) => {
              return (
                <option key={port.locationPath} value={port.locationPath} title={port.locationPath}>
                  {resourceLabel(identityFor(psu, port.locationPath, "ch341"), "Device " + port.deviceIndex + " · 可用")}
                </option>
              )
            })}
          </NativeSelect>
          <DeviceDetectButton
            detecting={detecting}
            disabled={!active || pending || detecting || isConnected}
            onClick={onRefresh}
          />
        </DeviceResourceRow>
      </Field>
    </div>
  )
}

export type DeviceSettingsKind = "powerSupply" | "powerMeter" | "spectrometer"

export const DeviceCard = memo(function DeviceCard({ title, icon: Icon, device, model, details, summary, visibleSummary, disabled = false, onOpenSettings }: { title: string; icon: LucideIcon; device?: DeviceSnapshot; model: string; details: Array<[string, string]>; summary?: string; visibleSummary?: string; disabled?: boolean; onOpenSettings: () => void }) {
  const connectionLabel = device?.detecting ? "识别中"
    : device?.state === "connected" ? "在线"
    : device?.state === "connecting" ? "连接中"
    : device?.state === "error" ? "异常" : "未连接"
  const activityLabel = device?.connected && device.outputEnabled === null ? "输出状态未确认" : device?.outputEnabled ? "输出中"
    : device?.running ? (title === "功率计" ? "测量中" : "采集中") : ""
  return <Tooltip.Provider delayDuration={250}>
    <Tooltip.Root>
      <Tooltip.Trigger asChild>
        <button
          aria-disabled={disabled}
          aria-label={`${title}信息${disabled ? "，测试期间设置已锁定" : "，点击打开设置"}`}
          className="device-rail-item"
          onClick={() => { if (!disabled) onOpenSettings() }}
          type="button"
        >
          <span className="device-rail-item__icon" data-active={device?.outputEnabled}><Icon className="size-4" /></span>
          <span className="device-rail-item__copy"><span><strong>{title}</strong><small title={model}>{model}</small></span><span className="device-rail-item__state"><StatusDot state={device?.detecting ? "connecting" : device?.state} />{connectionLabel}{activityLabel && <> · {activityLabel}</>}</span><span aria-hidden={!visibleSummary} className={`device-rail-item__summary ${visibleSummary ? "" : "is-empty"}`} title={visibleSummary}>{visibleSummary || "占位"}</span></span>
          <ChevronRight className="device-rail-item__chevron size-4" />
        </button>
      </Tooltip.Trigger>
      <Tooltip.Portal><Tooltip.Content className="device-info-tooltip" side="bottom" sideOffset={8} collisionPadding={12}>
        <strong>{title} · {model}</strong>
        <dl>{details.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value || "未配置"}</dd></div>)}</dl>
        {device?.state === "error" && <p className="text-destructive">{device.detail}</p>}
        <p>{disabled ? "测试期间仅查看参数" : "点击设备栏进入设置"}</p>
        <span className="sr-only">{summary}</span>
        <Tooltip.Arrow className="device-info-tooltip__arrow" />
      </Tooltip.Content></Tooltip.Portal>
    </Tooltip.Root>
  </Tooltip.Provider>
}, (previous, next) => (
  previous.title === next.title
  && previous.icon === next.icon
  && previous.model === next.model
  && previous.summary === next.summary
  && previous.visibleSummary === next.visibleSummary
  && previous.disabled === next.disabled
  && previous.onOpenSettings === next.onOpenSettings
  && previous.device?.state === next.device?.state
  && previous.device?.detail === next.device?.detail
  && previous.device?.detecting === next.device?.detecting
  && previous.device?.running === next.device?.running
  && previous.device?.outputEnabled === next.device?.outputEnabled
  && previous.details.length === next.details.length
  && previous.details.every(([label, value], index) => label === next.details[index][0] && value === next.details[index][1])
))

export function CustomCurrentPlanEditor({ config, update, disabled, maximumCurrentA }: {
  config: AppConfiguration
  update: UpdateConfig
  disabled: boolean
  maximumCurrentA?: number
}) {
  const holdCurrentMaximum = Math.min(maximumCurrentA ?? Number.POSITIVE_INFINITY, config.targetCurrentA)
  const updatePoint = (index: number, key: "currentA" | "dwellS", value: number) => {
    const points = config.customCurrentPoints.map((point, pointIndex) => (
      pointIndex === index ? { ...point, [key]: value } : point
    ))
    update("customCurrentPoints", points)
  }
  const addPoint = () => {
    if (config.customCurrentPoints.length >= MAX_CUSTOM_CURRENT_POINTS) return
    const previous = config.customCurrentPoints[config.customCurrentPoints.length - 1]
    const proposedCurrent = (previous?.currentA ?? 0) + 1
    const currentA = Math.max(config.initialCurrentA, Math.min(proposedCurrent, holdCurrentMaximum))
    update("customCurrentPoints", [
      ...config.customCurrentPoints,
      { currentA, dwellS: previous?.dwellS ?? 300 },
    ])
  }
  const removePoint = (index: number) => {
    if (config.customCurrentPoints.length <= 1) return
    update("customCurrentPoints", config.customCurrentPoints.filter((_point, pointIndex) => pointIndex !== index))
  }
  const totalDwellS = config.customCurrentPoints.reduce((total, point) => total + Math.max(0, point.dwellS), 0)

  return (
    <div className="custom-current-plan">
      <div className="custom-current-plan__header">
        <span>顺序</span><span>指定电流 (A)</span><span>停留时间 (s)</span><span aria-hidden="true" />
      </div>
      <div className="custom-current-plan__rows">
        {config.customCurrentPoints.map((point, index) => (
          <div className="custom-current-plan__row" key={index}>
            <span className="custom-current-plan__index">{index + 1}</span>
            <NumberInput aria-label={`第 ${index + 1} 个指定停留点`} disabled={disabled} max={holdCurrentMaximum} min={config.initialCurrentA} onChange={(val) => updatePoint(index, "currentA", val)} step="0.1" value={point.currentA} />
            <NumberInput aria-label={`第 ${index + 1} 个电流点停留时间`} disabled={disabled} min={0.1} onChange={(val) => updatePoint(index, "dwellS", val)} step="1" value={point.dwellS} />
            <button aria-label={`删除第 ${index + 1} 个电流点`} className="custom-current-plan__remove" disabled={disabled || config.customCurrentPoints.length <= 1} onClick={() => removePoint(index)} type="button"><X className="size-4" /></button>
          </div>
        ))}
      </div>
      <div className="custom-current-plan__footer">
        <p>{config.customCurrentPoints.length} 个停留点 · 合计停留 {formatDuration(totalDwellS)}</p>
        <Button disabled={disabled || config.customCurrentPoints.length >= MAX_CUSTOM_CURRENT_POINTS} onClick={addPoint} size="sm" type="button" variant="outline"><Plus className="size-3.5" /><span className="device-settings-button__label">增加停留点</span></Button>
      </div>
      <p className="custom-current-plan__hint">{config.powerSupplyKind === "ch341"
        ? "自动测试仍按起始、目标和步长逐点判稳；指定电流点会插入序列，判稳后按停留时间每 1 s 记录完整数据。"
        : "仅在列表中的电流点判稳和记录，过渡档不计入测试点。"}</p>
    </div>
  )
}

function AgingTimeField({ label, ms, unit, disabled, onTime, onUnit }: {
  label: string; ms: number; unit: AgingUnit; disabled: boolean
  onTime: (value: number) => void; onUnit: (unit: AgingUnit) => void
}) {
  const displayed = agingTime(ms, unit)
  return <Field label={label}>
    <div className="grid min-w-0 grid-cols-[minmax(0,1fr)_5rem] gap-2">
      <NumberInput aria-label={label} disabled={disabled} min={0} step="0.1" value={displayed}
        onChange={value => { if (value !== displayed) onTime(Math.round(value * agingUnits[unit].ms)) }} />
      <NativeSelect aria-label={label + "单位"} disabled={disabled} value={unit} onChange={value => onUnit(value as AgingUnit)}>
        {Object.entries(agingUnits).map(([key, item]) => <option key={key} value={key}>{item.label}</option>)}
      </NativeSelect>
    </div>
  </Field>
}

export function TestScriptSettingsForm({ snapshot, config, update, active, pending, onScriptSelect, icon }: {
  snapshot: BackendSnapshot | null; config: AppConfiguration; update: UpdateConfig; active: boolean; pending: boolean
  onScriptSelect?: (id: string) => void
  icon?: ReactNode
}) {
  const agingMode = config.selectedScriptId === "aging"
  const timedAging = config.selectedScriptId === "timed-aging"
  const plan = timedAging ? agingSummary(config) : null
  const setSchedule = (patch: Partial<AgingSchedule>) => {
    if (plan) update("agingSchedule", { ...plan.schedule, ...patch })
  }
  const maximumCurrentA = currentInputMaximum(config, snapshot)
  const serial = config.powerSupplyKind !== "ch341"
  const fixedRamp = timedAging && serial
  const ramp = serial ? serialAgingRamp(config.targetCurrentA) : config
  const description = timedAging
    ? "实际电流达标后计时，按记录间隔读取功率，不判稳。到期记录后自动下电。"
    : serial ? `${serialAgingRampHint}。仅在测试点判稳和记录。`
    : "选择参数脚本，修改升流节拍和安全下电参数后保存"
  const shutdownFields = <>
    <NumberField disabled={serial} label="下电步长 (A)" value={ramp.rampDownStepA} onChange={(v) => update("rampDownStepA", v)} max={maximumCurrentA} />
    <NumberField disabled={serial} label="下电间隔 (s)" value={ramp.rampDownIntervalS} onChange={(v) => update("rampDownIntervalS", v)} step="0.1" />
  </>
  return (
    <section className="power-settings-section power-settings-section--automatic">
      <div className="power-settings-section-heading">
        <p className="power-settings-section-title">{icon}测试脚本参数</p>
        <p className="power-settings-section-description">{description}</p>
      </div>
      <div className="power-settings-fields">
        <Field label="参数脚本">
          <NativeSelect
            aria-label="参数脚本"
            disabled={!active || pending}
            value={config.selectedScriptId}
            onChange={(scriptId) => {
              if (onScriptSelect) {
                onScriptSelect(scriptId)
              } else {
                const scripts = snapshot?.testScripts ?? BUILTIN_TEST_SCRIPT_OPTIONS
                const script = scripts.find((item) => item.id === scriptId)
                if (script) {
                  const next = applyTestScript(config, script)
                  for (const [key, val] of Object.entries(next)) {
                    update(key as keyof AppConfiguration, val as never)
                  }
                }
              }
            }}
          >
            {(snapshot?.testScripts ?? BUILTIN_TEST_SCRIPT_OPTIONS)
              .filter((script) => !script.powerSupplyKinds || script.powerSupplyKinds.includes(config.powerSupplyKind))
              .map((script) => <option key={script.id} value={script.id}>{script.name}</option>)}
          </NativeSelect>
        </Field>
        {plan ? <>
          <fieldset className="aging-current-stage">
            <legend>上电电流设置</legend>
            <ControlGrid className="power-settings-parameter-grid">
              <NumberField disabled={fixedRamp} label="起始电流 (A)" value={ramp.initialCurrentA} onChange={(v) => update("initialCurrentA", v)} max={maximumCurrentA} />
              <NumberField label="目标电流 (A)" value={config.targetCurrentA} onChange={(v) => update("targetCurrentA", v)} max={maximumCurrentA} />
              <NumberField disabled={fixedRamp} label="升流步长 (A)" value={ramp.currentStepA} onChange={(v) => update("currentStepA", v)} max={maximumCurrentA} />
            </ControlGrid>
          </fieldset>
          <fieldset className="aging-current-stage" aria-label="老化时间设置">
            <legend>
              老化时间设置
              <span className="order-last text-xs font-normal text-muted-foreground" role="status">
                {!plan.error && (plan.legacy ? "旧脚本共 " + plan.count + " 个记录点，修改时间后按间隔记录" : "共 " + plan.count + " 个记录点")}
              </span>
            </legend>
            <ControlGrid className="device-settings-field-grid">
              <AgingTimeField label="老化总时长" disabled={pending} ms={plan.schedule.durationMs} unit={plan.schedule.durationUnit}
                onTime={durationMs => setSchedule({ durationMs })} onUnit={durationUnit => setSchedule({ durationUnit })} />
              <AgingTimeField label="记录间隔" disabled={pending} ms={plan.schedule.intervalMs} unit={plan.schedule.intervalUnit}
                onTime={intervalMs => setSchedule({ intervalMs })} onUnit={intervalUnit => setSchedule({ intervalUnit })} />
            </ControlGrid>
            {plan.error && <p className="mt-1 text-xs text-destructive" role="status">{plan.error}</p>}
          </fieldset>
          <fieldset className="aging-current-stage">
            <legend>下电电流设置</legend>
            <ControlGrid className="device-settings-field-grid">{shutdownFields}</ControlGrid>
          </fieldset>
        </> : <>
          <ControlGrid className="power-settings-parameter-grid">
            <NumberField disabled={agingMode} label="起始电流 (A)" value={config.initialCurrentA} onChange={(v) => update("initialCurrentA", v)} max={maximumCurrentA} />
            <NumberField disabled={agingMode} label="目标电流 (A)" value={config.targetCurrentA} onChange={(v) => update("targetCurrentA", v)} max={maximumCurrentA} />
            <NumberField disabled={agingMode} label="电流间隔 (A)" value={config.currentStepA} onChange={(v) => update("currentStepA", v)} max={maximumCurrentA} />
          </ControlGrid>
          {agingMode ? <div className="custom-current-plan">
            <p className="custom-current-plan__hint">CH341 从 2 A 开始，每步增加 2 A；每步等待 1 s，硬件命令保护下实际下发间隔不短于 1.1 s。到达 20 A 后不判稳，立即开始 2 小时老化计时。</p>
          </div> : config.currentPlanMode === "custom" && <CustomCurrentPlanEditor config={config} disabled={pending} maximumCurrentA={currentInputMaximum(config, snapshot)} update={update} />}
          <ControlGrid className="power-settings-parameter-grid power-settings-parameter-grid--safety">
            <NumberField label="单点超时 (s)" value={config.pointTimeoutS} onChange={(v) => update("pointTimeoutS", v)} />
            {shutdownFields}
          </ControlGrid>
        </>}
      </div>
    </section>
  )
}

type PanelEntryMode = { checked: boolean; onChange: (checked: boolean) => void }

export function PowerSupplySettingsForm({ snapshot, config, update, active, pending, run, onScriptSelect, mode = "auto", panelEntryMode, stationPower = false }: {
  stationPower?: boolean
  snapshot: BackendSnapshot | null; config: AppConfiguration; update: UpdateConfig; active: boolean; pending: boolean; run: RunCommand
  onScriptSelect?: (id: string) => void; mode?: "auto" | "manual"; panelEntryMode?: PanelEntryMode
}) {
  const psu = snapshot?.devices.powerSupply
  const serialSupply = serialPowerSupply(config.powerSupplyKind)
  const azSupply = config.powerSupplyKind === "az"
  const cotekSupply = config.powerSupplyKind === "cotek"
  const ruSupply = config.powerSupplyKind === "ru"
  const xfrSupply = config.powerSupplyKind === "xfr"
  const shutdownUnconfirmed = (!serialSupply || serialSupply.confirmedShutdown) && snapshot?.safety.shutdown.requested === true
    && !snapshot.safety.shutdown.confirmed
  const outputNeedsClosing = Boolean(psu?.outputEnabled || shutdownUnconfirmed)
  const serialLabel = azSupply ? "格平" : cotekSupply ? "COTEK" : xfrSupply ? "XFR 150-18" : serialSupply?.model
  const resourceKey = serialSupply?.resourceKey ?? "tdkResource"
  const voltageKey = serialSupply?.voltageKey ?? "tdkVoltageV"
  const selectedResource = config[resourceKey].trim()
  const locked = !active || pending || Boolean(psu?.detecting || psu?.connected)
  const matchingScan = snapshot?.configuration?.powerSupplyKind === config.powerSupplyKind
    && (!azSupply || snapshot.configuration.azBaudRate === config.azBaudRate)
  const scanned = stationPower && !matchingScan ? undefined : psu
  const resources = scanned?.resources ?? []
  const supplyIdentity = identityFor(scanned, selectedResource, config.powerSupplyKind, config.azAddress)
  const azDevices = azSupply && matchingScan
    ? scanned?.identities?.filter(row => row.kind === "az" && !row.remembered && row.resource === selectedResource) ?? []
    : []
  const selectPort = (value: string) => {
    update(resourceKey, value)
    if (!azSupply) return
    const rows = scanned?.identities?.filter(row => row.kind === "az" && row.resource === value)
    if (rows?.length && rows[0].address && !rows.some(row => row.address === config.azAddress)) {
      update("azAddress", rows[0].address)
    }
  }
  const portSelector = <NativeSelect disabled={locked} value={selectedResource} onChange={selectPort}>
    <option value="">{resources.length ? "请选择电源串口" : "请点击识别电源"}</option>
    {selectedResource && !resources.includes(selectedResource) && <option value={selectedResource} title={selectedResource}>{azSupply ? azPortLabel(scanned, selectedResource) : resourceLabel(supplyIdentity, selectedResource)}</option>}
    {resources.map(resource => <option key={resource} value={resource} title={resource}>{azSupply ? azPortLabel(scanned, resource) : resourceLabel(identityFor(scanned, resource, config.powerSupplyKind), resource)}</option>)}
  </NativeSelect>
  const detect = <DeviceDetectButton detecting={psu?.detecting} disabled={locked} onClick={() => run("device.refresh", { device: "powerSupply" }, true)} />
  const azBaud = azSupply && <Field label="波特率">
    <NativeSelect disabled={locked} value={String(config.azBaudRate)} onChange={value => update("azBaudRate", Number(value))}>
      {AZ_BAUD_RATES.map(baud => <option key={baud} value={baud}>{baud}</option>)}
    </NativeSelect>
  </Field>
  const azAddress = azSupply && <NativeSelect ariaLabel="电源地址" disabled={locked} value={String(config.azAddress)} onChange={value => update("azAddress", Number(value))}>
    {azDevices.length ? azDevices.map(row => (
      <option key={row.address} value={row.address} disabled={row.conflict} title={resourceLabel(row, row.resource)}>
        {row.address?.toString(16).toUpperCase()} · {row.conflict ? "身份重复" : row.name || "SN " + row.serial}
      </option>
    )) : Array.from({ length: 15 }, (_, i) => i + 1).map(address => (
      <option key={address} value={address}>{address.toString(16).toUpperCase()}</option>
    ))}
  </NativeSelect>
  const agingMode = config.selectedScriptId === "aging"
  return (
    <div className="power-settings-layout" data-mode={mode}>
      <section className="power-settings-section">
        {stationPower ? <h3 className="station-communication-title"><SlidersHorizontal />通信设置</h3> : <div className="power-settings-section-heading">
          <p className="power-settings-section-title"><Zap aria-hidden="true" />{mode === "manual" ? "硬件配置与读取" : "手动控制"}</p>
          <p className="power-settings-section-description">{azSupply ? "额定 250 V / 12 A · 先设置电压，再开启输出" : cotekSupply ? "额定 200 V / 15 A · 连接后先设置电压，再开启输出" : mode === "manual" ? "选择控制器与硬件资源，并执行状态读取" : "连接设备并执行输出控制与状态读取"}</p>
        </div> }
        <div className="power-settings-fields">
          <Field label="控制器"><NativeSelect disabled={locked} value={config.powerSupplyKind} onChange={(v) => updatePowerSupplyKind(config, update, v as AppConfiguration["powerSupplyKind"])}>
            <option value="ch341">CH341 I²C</option>
            {Object.entries(serialPowerSupplies).map(([kind, supply]) => (
              <option key={kind} value={kind} disabled={agingMode}>{supply.optionLabel}{agingMode ? "（AU 老化测试不可用）" : ""}</option>
            ))}
          </NativeSelect></Field>
          {config.powerSupplyKind === "tdk" && (
            <ControlGrid className="power-settings-value-grid">
              <Field label="波特率"><NativeSelect disabled={!active || pending || psu?.detecting || psu?.connected} value={String(config.tdkBaudRate)} onChange={(value) => update("tdkBaudRate", Number(value))}>
                {TDK_BAUD_RATES.map((baud) => <option key={baud} value={baud}>{baud}</option>)}
              </NativeSelect></Field>
            </ControlGrid>
          )}
          {azSupply && stationPower ? <>
            <div className="station-serial-row">
              <Field label="格平串口">{portSelector}</Field>
              {azBaud}
              {detect}
            </div>
            <div className="station-addresses">
              <DeviceResourceRow key={selectedResource + ":" + config.azBaudRate} device="powerSupply" row={supplyIdentity}
                headerAction={<span>电源地址</span>} missing={scanned?.missingAlias} disabled={locked} run={run}>
                {azDevices.length
                  ? <AzAddressList devices={azDevices} selected={config.azAddress} disabled={locked} onSelect={value => update("azAddress", value)} />
                  : azAddress}
              </DeviceResourceRow>
            </div>
          </> : serialSupply ? <>
            <Field label={azSupply ? "格平串口" : `${serialLabel} 串口`}>
              <DeviceResourceRow key={supplyIdentity?.key ?? config.powerSupplyKind + selectedResource} device="powerSupply"
                row={supplyIdentity} missing={scanned?.missingAlias} disabled={locked} run={run}>
                {portSelector}
                {detect}
              </DeviceResourceRow>
            </Field>
            {azSupply && <ControlGrid className="power-settings-value-grid power-settings-az">
              {azBaud}
              <Field label="电源地址">{azAddress}</Field>
            </ControlGrid>}
          </> : (
            <Ch341PortSelector
              run={run}
              config={config}
              snapshot={snapshot}
              active={active}
              pending={pending}
              layout="stacked"
              update={update}
              onRefresh={() => run("device.refresh", { device: "powerSupply" }, true)}
            />
          )}
          {cotekSupply && (
            <ControlGrid className="power-settings-value-grid">
              <Field label="波特率"><NativeSelect disabled value="4800" onChange={() => {}}>
                <option value="4800">4800</option>
              </NativeSelect></Field>
              <Field label="电源地址"><NativeSelect disabled={!active || pending || psu?.detecting || psu?.connected} value={String(config.cotekAddress)} onChange={(value) => update("cotekAddress", Number(value))}>
                {[0, 1, 2, 3, 4, 5, 6, 7].map((address) => <option key={address} value={address}>{address}</option>)}
              </NativeSelect></Field>
            </ControlGrid>
          )}
          {ruSupply && (
            <ControlGrid className="power-settings-value-grid">
              <Field label="波特率"><NativeSelect disabled={!active || pending || psu?.detecting || psu?.connected} value={String(config.ruBaudRate)} onChange={(value) => update("ruBaudRate", Number(value))}>
                {[1200, 2400, 4800, 9600, 14400, 19200, 38400, 43000, 57600, 115200].map((baud) => <option key={baud} value={baud}>{baud}</option>)}
              </NativeSelect></Field>
              <NumberField label="电源地址 (1–255)" value={config.ruAddress} onChange={(value) => update("ruAddress", value)} min={1} max={255} step="1" disabled={!active || pending || psu?.detecting || psu?.connected} />
            </ControlGrid>
          )}
          {xfrSupply && (
            <ControlGrid className="power-settings-value-grid">
              <Field label="波特率"><NativeSelect disabled={!active || pending || psu?.detecting || psu?.connected} value={String(config.xfrBaudRate)} onChange={(value) => update("xfrBaudRate", Number(value))}>
                {XFR_BAUD_RATES.map((baud) => <option key={baud} value={baud}>{baud}</option>)}
              </NativeSelect></Field>
            </ControlGrid>
          )}
          {mode === "manual" ? (
            config.powerSupplyKind === "ch341" && (
              <ControlGrid className="power-settings-action-grid">
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "outputVoltage" })} size="sm" variant="outline"><span className="device-settings-button__label">读取输出电压</span></Button>
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "outputCurrent" })} size="sm" variant="outline"><span className="device-settings-button__label">读取输出电流</span></Button>
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "inputVoltage" })} size="sm" variant="outline"><span className="device-settings-button__label">读取输入电压</span></Button>
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "temperature" })} size="sm" variant="outline"><span className="device-settings-button__label">读取模块温度</span></Button>
              </ControlGrid>
            )
          ) : (
            <>
              {serialSupply ? <>
                <ControlGrid className="power-settings-action-grid">
                  <Button className={psu?.connected ? "power-settings-disconnect" : undefined} aria-disabled={psu?.detecting || undefined} disabled={!active || pending || (azSupply && !psu?.connected && (!selectedResource || Boolean(supplyIdentity?.conflict)))} onClick={() => void run(psu?.connected ? "powerSupply.disconnect" : "powerSupply.connect", {}, true)} variant={psu?.connected ? "destructive" : "default"}><span className="device-settings-button__label">{psu?.connected ? "安全断开" : azSupply ? "连接格平" : `连接 ${serialLabel}`}</span></Button>
                  <Button className={psu?.outputEnabled ? "btn-power-active" : ""} disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.setOutput", { enabled: !outputNeedsClosing }, (cotekSupply || azSupply) && !outputNeedsClosing)} variant={outputNeedsClosing ? "destructive" : "default"}>{psu?.outputEnabled && <span className="size-2 rounded-full bg-white animate-pulse shrink-0 mr-1.5 inline-block" />}<span className="device-settings-button__label">{outputNeedsClosing ? "关闭输出" : "开启输出"}</span></Button>
                </ControlGrid>
                <ControlGrid className="power-settings-value-grid">
                  <ParameterControl>
                    <NumberField label="输出电压 (V)" value={config[voltageKey]} onChange={(v) => update(voltageKey, v)} max={azSupply ? AZ_MAX_VOLTAGE_V : cotekSupply ? COTEK_MAX_VOLTAGE_V : xfrSupply ? XFR_MAX_VOLTAGE_V : undefined} step="0.1" />
                    <Button disabled={!active || pending || !psu?.connected || shutdownUnconfirmed || (azSupply && !!psu.outputEnabled)} onClick={() => void run("powerSupply.setVoltage", { voltageV: config[voltageKey] }, true)} variant="outline"><span className="device-settings-button__label">设置电压</span></Button>
                  </ParameterControl>
                  <ParameterControl>
                    <NumberField label="设定电流 (A)" value={config.setCurrentA} onChange={(v) => update("setCurrentA", v)} max={currentInputMaximum(config, snapshot)} step="0.1" />
                    <Button disabled={!active || pending || !psu?.connected || ((cotekSupply || azSupply) && !psu.outputEnabled) || (shutdownUnconfirmed && config.setCurrentA > 0)} onClick={() => void run("powerSupply.setCurrent", { currentA: config.setCurrentA }, true)} variant="outline"><span className="device-settings-button__label">设置电流</span></Button>
                  </ParameterControl>
                </ControlGrid>
              </> : <>
                <div className="power-settings-connection">
                {(() => {
                  const selectedLoc = config.ch341SelectedLocationPath
                  const port = snapshot?.devices?.powerSupply?.ch341?.ports?.find((p) => p.locationPath === selectedLoc)
                  const isCh341ReadyToConnect = Boolean(
                    port?.online &&
                    snapshot?.devices?.powerSupply?.ch341?.discoveryState === "ready"
                  )
                  const btnText = psu?.connected
                    ? "安全断开"
                    : port?.online
                    ? `连接 Device ${port.deviceIndex}`
                    : "连接电源"
                  return (
                    <Button
                      className={psu?.connected ? "power-settings-disconnect" : undefined}
                      aria-disabled={psu?.detecting || undefined} disabled={!active || pending || (!psu?.connected && !isCh341ReadyToConnect)}
                      onClick={() => void run(psu?.connected ? "powerSupply.disconnect" : "powerSupply.connect", {}, true)}
                      variant={psu?.connected ? "destructive" : "default"}
                    >
                      <span className="device-settings-button__label">{btnText}</span>
                    </Button>
                  )
                })()}
                </div>
                <ControlGrid className="power-settings-action-grid">
                  <LpowerOutputControls disabled={!active || pending || !psu?.connected} outputEnabled={psu?.outputEnabled}
                    shutdownUnconfirmed={Boolean(shutdownUnconfirmed)} onChange={(enabled) => run("powerSupply.setOutput", { enabled })} />
                </ControlGrid>
                <Field label="设定电流 (A)">
                  <ControlRow className="gap-2.5">
                    <NumberInput value={config.setCurrentA} onChange={(v) => update("setCurrentA", v)} max={currentInputMaximum(config, snapshot)} step="0.1" />
                    <Button disabled={!active || pending || !psu?.connected || !psu.outputEnabled || shutdownUnconfirmed} onClick={() => void run("powerSupply.setCurrent", { currentA: config.setCurrentA }, true)}><span className="device-settings-button__label">设置电流</span></Button>
                  </ControlRow>
                </Field>
                <ControlGrid className="power-settings-action-grid">
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "outputVoltage" })} size="sm" variant="outline"><span className="device-settings-button__label">读取输出电压</span></Button>
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "outputCurrent" })} size="sm" variant="outline"><span className="device-settings-button__label">读取输出电流</span></Button>
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "inputVoltage" })} size="sm" variant="outline"><span className="device-settings-button__label">读取输入电压</span></Button>
                <Button className="active:bg-primary/20 transition-colors" disabled={!active || pending || !psu?.connected} onClick={() => void run("powerSupply.read", { value: "temperature" })} size="sm" variant="outline"><span className="device-settings-button__label">读取模块温度</span></Button>
                <p className="col-span-full text-xs text-muted-foreground">
                  回读：输入 {formatNumber(psu?.inputVoltageV, " V", 2)} · 输出 {formatNumber(psu?.outputVoltageV, " V", 2)} · 电流 {formatNumber(psu?.outputCurrentA, " A", 2)} · 温度 {formatNumber(psu?.temperatureC, " °C", 2)}
                </p>
                </ControlGrid>
              </>}
            </>
          )}
          {mode === "manual" && !serialSupply && <p className="text-xs text-muted-foreground">
            回读：输入 {formatNumber(psu?.inputVoltageV, " V", 2)} · 输出 {formatNumber(psu?.outputVoltageV, " V", 2)} · 电流 {formatNumber(psu?.outputCurrentA, " A", 2)} · 温度 {formatNumber(psu?.temperatureC, " °C", 2)}
          </p>}
          {mode === "manual" && !psu?.connected && panelEntryMode && (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
              <label className="device-settings-checkbox">
                <input type="checkbox" checked={panelEntryMode.checked} disabled={!active || pending}
                  onChange={event => panelEntryMode.onChange(event.target.checked)} />
                手动录入面板读数
              </label>
              <span className="text-xs text-muted-foreground">切换后立即生效</span>
            </div>
          )}
        </div>
      </section>
      {mode === "auto" && <TestScriptSettingsForm icon={<SlidersHorizontal aria-hidden="true" />} snapshot={snapshot} config={config} update={update} active={active} pending={pending} onScriptSelect={onScriptSelect} />}
    </div>
  )
}

export type PowerMeterProfileDraftIntent = "new" | "copy" | "save"

export interface PowerMeterProfileDraft {
  name: string
  softwareGain: number
  wavelengthNm: number
  notes: string
  operator: string
  reason: string
}

export function selectedPowerMeterRevision(library: PowerMeterCoefficientLibrary | null): PowerMeterCoefficientRevision | null {
  if (!library) return null
  const profile = library.profiles.find((item) => item.id === library.selectedProfileId)
  return profile?.versions.find((revision) => revision.version === library.selectedVersion)
    ?? profile?.versions[profile.versions.length - 1]
    ?? null
}

export function formatProfileTimestamp(value: string): string {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value || "时间未知" : date.toLocaleString("zh-CN", { hour12: false })
}

export function PowerMeterProfileEditor({ snapshot, config, active, pending, run, compact = false, onManage, embedded = false }: {
  snapshot: BackendSnapshot | null
  config: AppConfiguration
  active: boolean
  pending: boolean
  run: RunCommand
  compact?: boolean
  onManage?: () => void
  embedded?: boolean
}) {
  const meter = snapshot?.devices.powerMeter
  const library = powerMeterCoefficientLibraryForResource(
    meter,
    config.powerMeterResource,
    snapshot?.configuration?.powerMeterResource,
  )
  const identity = powerMeterIdentityForResource(
    meter,
    config.powerMeterResource,
    snapshot?.configuration?.powerMeterResource,
    { driverKind: config.powerMeterDriverKind, serialNumber: config.powerMeterSerialNumber },
  )
  const { driverKind, serialNumber } = identity
  const displaySerial = identityFor(meter, config.powerMeterResource)?.serial || serialNumber
  const selectedProfile = library?.profiles.find((profile) => profile.id === library.selectedProfileId) ?? null
  const selectedRevision = selectedPowerMeterRevision(library)
  const [draftIntent, setDraftIntent] = useState<PowerMeterProfileDraftIntent | null>(null)
  const [draft, setDraft] = useState<PowerMeterProfileDraft>({
    name: "",
    softwareGain: config.softwareGain,
    wavelengthNm: config.powerMeterWavelengthNm,
    notes: "",
    operator: "",
    reason: "",
  })
  const [draftTarget, setDraftTarget] = useState<{ profileId: string; expectedVersion: number } | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<{ profileId: string; expectedVersion: number; name: string } | null>(null)
  const manageButtonRef = useRef<HTMLButtonElement>(null)
  const deleteCancelRef = useRef<HTMLButtonElement>(null)
  const newButtonRef = useRef<HTMLButtonElement>(null)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const probeIdentity = `${powerMeterResourceValue(config.powerMeterResource)}:${driverKind}:${serialNumber}`
  const draftTargetProfile = draftTarget ? library?.profiles.find((profile) => profile.id === draftTarget.profileId) : null
  const draftTargetLatestVersion = draftTargetProfile?.versions[draftTargetProfile.versions.length - 1]?.version
  const draftStale = Boolean(
    draftIntent === "save"
    && draftTarget
    && (draftTargetLatestVersion === undefined || draftTargetLatestVersion !== draftTarget.expectedVersion),
  )
  const automaticActive = Boolean(snapshot && !["idle", "completed"].includes(snapshot.automaticTest.state))
  const pendingManualPoints = snapshot?.manualTest?.pendingCount ?? 0
  const unavailable = !active || !driverKind || !serialNumber || Boolean(meter?.detecting || meter?.running) || automaticActive || pendingManualPoints > 0
  const mutationLocked = unavailable || pending || busy
  const profileCommandLock = useRef(false)
  const lockReason = !serialNumber
    ? "请先识别并选择带探头 SN 的功率计"
    : meter?.running
      ? "停止采集后可更换设备、修改方案或调零"
      : automaticActive
        ? "自动测试进行中，不能切换或修改方案"
        : pendingManualPoints > 0
          ? `请先保存 ${pendingManualPoints} 个未保存的手动测试点`
          : ""

  useEffect(() => {
    setDraftIntent(null)
    setDraftTarget(null)
    setDeleteTarget(null)
    setHistoryOpen(false)
    setError("")
  }, [probeIdentity])

  useEffect(() => {
    if (deleteTarget) deleteCancelRef.current?.focus()
  }, [deleteTarget])

  const focusProfileActions = () => {
    requestAnimationFrame(() => {
      const target = manageButtonRef.current
      if (target && !target.disabled) target.focus()
      else newButtonRef.current?.focus()
    })
  }

  const closeProfileEdit = () => {
    if (profileCommandLock.current) return
    setDraftIntent(null)
    setDraftTarget(null)
    setDeleteTarget(null)
    setError("")
    focusProfileActions()
  }

  const beginDraft = (intent: PowerMeterProfileDraftIntent) => {
    const source = selectedRevision
    setDraft({
      name: intent === "new" ? "" : intent === "copy" ? `${source?.name ?? "系数方案"} 副本` : source?.name ?? "",
      softwareGain: source?.softwareGain ?? config.softwareGain,
      wavelengthNm: source?.wavelengthNm ?? config.powerMeterWavelengthNm,
      notes: source?.notes ?? "",
      operator: "",
      reason: "",
    })
    setHistoryOpen(false)
    setError("")
    setDraftTarget(intent === "save" && selectedProfile && selectedRevision
      ? { profileId: selectedProfile.id, expectedVersion: selectedProfile.versions[selectedProfile.versions.length - 1]?.version ?? selectedRevision.version }
      : null)
    setDraftIntent(intent)
  }

  const perform = async (method: Extract<CommandName, `powerMeter.profile.${string}`>, params: Record<string, unknown>) => {
    if (mutationLocked || profileCommandLock.current || !driverKind || !serialNumber) return
    profileCommandLock.current = true
    setBusy(true)
    try {
      const result = await run(method, { driverKind, serialNumber, ...params }, true)
      if (!result) throw new Error("操作未执行，请等待当前设备命令完成后重试")
      setError("")
      setDraftIntent(null)
      setDraftTarget(null)
      setDeleteTarget(null)
      setHistoryOpen(false)
      if (draftIntent || deleteTarget) focusProfileActions()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
      throw reason
    } finally {
      profileCommandLock.current = false
      setBusy(false)
    }
  }

  const selectProfile = async (profileId: string) => {
    if (!library || profileId === library.selectedProfileId) return
    const profile = library.profiles.find((item) => item.id === profileId)
    const latest = profile?.versions[profile.versions.length - 1]
    if (!latest) return
    await perform("powerMeter.profile.select", { profileId, expectedVersion: latest.version }).catch(() => undefined)
  }

  const saveDraft = async () => {
    if (!draftIntent) return
    if (!draft.name.trim()) {
      setError("请填写方案名称")
      return
    }
    if (![draft.softwareGain, draft.wavelengthNm].every((value) => Number.isFinite(value) && value > 0)) {
      setError("功率系数和校准波长必须是大于零的数值")
      return
    }
    const values = {
      name: draft.name.trim(),
      softwareGain: draft.softwareGain,
      wavelengthNm: draft.wavelengthNm,
      notes: draft.notes.trim(),
      operator: draft.operator.trim(),
      reason: draft.reason.trim(),
    }
    if (draftIntent === "save") {
      if (!draftTarget) {
        setError("原方案版本已不可用，请取消后重新编辑")
        return
      }
      await perform("powerMeter.profile.save", {
        profileId: draftTarget.profileId,
        expectedVersion: draftTarget.expectedVersion,
        ...values,
      }).catch(() => undefined)
      return
    }
    await perform("powerMeter.profile.create", values).catch(() => undefined)
  }

  const restoreRevision = async (revision: PowerMeterCoefficientRevision) => {
    if (!selectedProfile) return
    const latest = selectedProfile.versions[selectedProfile.versions.length - 1]
    if (!latest || revision.version === latest.version) return
    await perform("powerMeter.profile.restore", {
      profileId: selectedProfile.id,
      expectedVersion: latest.version,
      restoreVersion: revision.version,
      reason: `恢复 v${revision.version}`,
    }).catch(() => undefined)
  }

  const beginDelete = () => {
    if (mutationLocked || profileCommandLock.current || !selectedProfile) return
    const latest = selectedProfile.versions[selectedProfile.versions.length - 1]
    if (!latest) return
    setError("")
    setHistoryOpen(false)
    setDeleteTarget({ profileId: selectedProfile.id, expectedVersion: latest.version, name: latest.name })
  }

  const deleteProfile = async () => {
    if (!deleteTarget) return
    await perform("powerMeter.profile.delete", {
      profileId: deleteTarget.profileId,
      expectedVersion: deleteTarget.expectedVersion,
    }).catch(() => undefined)
  }

  const replacementProfile = deleteTarget ? library?.profiles.find((profile) => profile.id !== deleteTarget.profileId) : null
  const replacementRevision = replacementProfile?.versions[replacementProfile.versions.length - 1]

  const updateDraft = <K extends keyof PowerMeterProfileDraft>(key: K, value: PowerMeterProfileDraft[K]) => {
    setDraft((current) => ({ ...current, [key]: value }))
  }

  if (onManage) return <>
    <Field className="manual-device-inline-field" label="当前方案" layout="inline">
      <ControlRow>
        <NativeSelect ariaLabel="手动测试系数方案" disabled={mutationLocked || !serialNumber || !library?.profiles.length} value={library?.selectedProfileId ?? ""} onChange={(value) => void selectProfile(value)}>
          {library?.profiles.length ? library.profiles.map((profile) => {
            const revision = profile.versions[profile.versions.length - 1]
            return <option key={profile.id} value={profile.id}>{revision?.name ?? "未命名方案"} · v{revision?.version ?? 0}</option>
          }) : <option value="">{serialNumber ? "暂无可用方案" : "未识别探头"}</option>}
        </NativeSelect>
        <Button disabled={!active || pending} onClick={onManage} variant="outline"><SlidersHorizontal className="size-3.5" />方案管理</Button>
      </ControlRow>
    </Field>
    {error && <p className="text-xs text-destructive" role="alert">{error}</p>}
  </>

  const hasProfiles = Boolean(library?.profiles.length)
  const editing = Boolean(draftIntent || deleteTarget)
  return (
    <section aria-label="系数方案" aria-busy={busy} data-editing={editing} {...busyInteraction(() => pending || profileCommandLock.current)}
      className={`power-meter-profile ${compact ? "power-meter-profile--compact" : ""}`}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.defaultPrevented || event.nativeEvent.isComposing) return
        if (!editing && !historyOpen) return
        event.preventDefault()
        event.stopPropagation()
        if (editing) closeProfileEdit()
        else setHistoryOpen(false)
      }}>
      {(!embedded || editing) && serialNumber && <p className="power-meter-profile__identity" title={serialNumber}>探头 SN {displaySerial}</p>}

      {!editing && hasProfiles && library && <div className="power-meter-profile__row">
        <Field label="系数方案" className="min-w-0">
          <NativeSelect
            ariaLabel="系数方案"
            disabled={unavailable}
            value={library.selectedProfileId}
            onChange={(value) => void selectProfile(value)}
          >
            {library.profiles.map((profile) => {
              const revision = profile.versions[profile.versions.length - 1]
              const label = `${revision?.name ?? "未命名方案"} · v${revision?.version ?? 0}`
              return <option key={profile.id} value={profile.id} title={label}>{label}</option>
            })}
          </NativeSelect>
        </Field>
        <dl className="power-meter-profile__values">
          <div><dt>功率系数</dt><dd>{selectedRevision ? `× ${formatTrimmedNumber(selectedRevision.softwareGain, 6)}` : "—"}</dd></div>
          <div><dt>校准波长</dt><dd>{!selectedRevision ? "—" : selectedRevision.wavelengthNm == null ? "待补充" : `${formatTrimmedNumber(selectedRevision.wavelengthNm, 3)} nm`}</dd></div>
        </dl>
        <div className="power-meter-profile__actions">
          <DropdownMenu.Root modal={false}>
            <DropdownMenu.Trigger asChild>
              <Button ref={manageButtonRef} variant="ghost" size="icon" title="管理方案和查看历史" aria-label="管理方案"><Ellipsis /></Button>
            </DropdownMenu.Trigger>
            <DropdownMenu.Content className="display-menu power-meter-profile__menu" align="end" sideOffset={4} collisionPadding={8}>
              <DropdownMenu.Item className="display-menu__item" disabled={!selectedProfile} onSelect={() => setHistoryOpen(current => !current)}>
                <History />{historyOpen ? "收起历史" : "查看历史"}
              </DropdownMenu.Item>
              {meter?.running ? <DropdownMenu.Label className="power-meter-profile__lock">停止采集后可修改</DropdownMenu.Label> : <>
                <DropdownMenu.Item className="display-menu__item" disabled={!selectedRevision || mutationLocked} onSelect={() => beginDraft("save")}><Pencil />编辑方案</DropdownMenu.Item>
                <DropdownMenu.Item className="display-menu__item" disabled={mutationLocked} onSelect={() => beginDraft("new")}><Plus />新建方案</DropdownMenu.Item>
                <DropdownMenu.Item className="display-menu__item" disabled={!selectedRevision || mutationLocked} onSelect={() => beginDraft("copy")}><Copy />另存为</DropdownMenu.Item>
                <DropdownMenu.Separator className="display-menu__separator" />
                <DropdownMenu.Item className="display-menu__item text-destructive" disabled={!selectedProfile || mutationLocked} onSelect={beginDelete}><Trash2 />删除方案</DropdownMenu.Item>
              </>}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
        </div>
      </div>}
      {!editing && !hasProfiles && serialNumber && <div className="power-meter-profile__empty">
        <span>此探头暂无系数方案</span>
        <Button ref={newButtonRef} disabled={unavailable} onClick={() => beginDraft("new")} variant="outline"><Plus />新建方案</Button>
      </div>}
      {!editing && selectedRevision?.notes && <p className="power-meter-profile__notes">{selectedRevision.notes}</p>}
      {!editing && selectedRevision && selectedRevision.wavelengthNm == null &&
        <p className="power-meter-profile__message is-warning">请在「…」中编辑方案，补充校准波长</p>}

      {draftIntent && <div className="power-meter-profile__draft">
        <strong>{draftIntent === "save" ? "编辑方案" : draftIntent === "copy" ? "另存为新方案" : "新建方案"}</strong>
        <ControlGrid className="power-meter-profile__fields">
          <Field label="方案名称"><Input autoFocus disabled={unavailable} maxLength={60} value={draft.name} onChange={(event) => updateDraft("name", event.target.value)} /></Field>
          <NumberField disabled={unavailable} label="功率系数" min={0.000001} step="0.001" value={draft.softwareGain} onChange={(value) => updateDraft("softwareGain", value)} />
          <NumberField disabled={unavailable} label="校准波长 (nm)" min={0.000001} step="0.1" value={draft.wavelengthNm} onChange={(value) => updateDraft("wavelengthNm", value)} />
        </ControlGrid>
        <Field label="条件备注"><textarea aria-label="条件备注" className="power-meter-profile__textarea" disabled={unavailable} maxLength={300} rows={2} value={draft.notes} onChange={(event) => updateDraft("notes", event.target.value)} /></Field>
        <details>
          <summary>修改人和原因（可选）</summary>
          <ControlGrid className="device-settings-field-grid mt-2">
            <Field label="修改人"><Input disabled={unavailable} maxLength={60} value={draft.operator} onChange={(event) => updateDraft("operator", event.target.value)} /></Field>
            <Field label="修改原因"><Input disabled={unavailable} maxLength={120} value={draft.reason} onChange={(event) => updateDraft("reason", event.target.value)} /></Field>
          </ControlGrid>
        </details>
        <div className="power-meter-profile__draft-actions">
          <Button aria-disabled={busy} onClick={closeProfileEdit} size="sm" variant="outline">取消</Button>
          <Button aria-busy={busy} disabled={unavailable} onClick={() => void saveDraft()} size="sm"><Save className="size-3.5" />{busy ? "保存中…" : "保存方案"}</Button>
        </div>
        {draftStale && <p className="power-meter-profile__message is-warning">方案有新版本，当前草稿无法覆盖。请取消编辑后查看最新版本。</p>}
      </div>}

      {deleteTarget && <div className="power-meter-profile__delete" role="group" aria-label="删除方案确认">
        <p><strong>确认删除「{deleteTarget.name}」及全部历史版本？</strong></p>
        <p>删除后无法恢复，不影响已保存的测试记录。{replacementRevision ? `将切换到「${replacementRevision.name}」。` : "删除后须新建方案才能采集。"}</p>
        <div className="power-meter-profile__draft-actions">
          <Button ref={deleteCancelRef} aria-disabled={busy || undefined} onClick={closeProfileEdit} size="sm" variant="outline">取消删除</Button>
          <Button aria-busy={busy} aria-disabled={mutationLocked || undefined} disabled={unavailable} onClick={() => void deleteProfile()} size="sm" variant="destructive">{busy ? "删除中…" : "确认删除"}</Button>
        </div>
      </div>}

      {historyOpen && selectedProfile && <div className="power-meter-profile__history">
        {[...selectedProfile.versions].reverse().map((revision, index) => (
          <article className="power-meter-profile__history-item" key={revision.version}>
            <div>
              <strong>v{revision.version} · {revision.name}</strong>
              <span>{formatProfileTimestamp(revision.createdAt)}</span>
            </div>
            <p>× {formatTrimmedNumber(revision.softwareGain, 6)} · {revision.wavelengthNm == null ? "波长待补充" : `${formatTrimmedNumber(revision.wavelengthNm, 3)} nm`}</p>
            {(revision.operator || revision.reason) && <p>{[revision.operator && `修改人：${revision.operator}`, revision.reason && `原因：${revision.reason}`].filter(Boolean).join(" · ")}</p>}
            <Button disabled={unavailable || index === 0} onClick={() => void restoreRevision(revision)} size="sm" variant="ghost"><RotateCcw className="size-3.5" />{index === 0 ? "当前版本" : "恢复此版本"}</Button>
          </article>
        ))}
      </div>}

      {(error || (lockReason && (!meter?.running || !hasProfiles || editing))) &&
        <p aria-live="polite" className={`power-meter-profile__message ${error ? "is-error" : ""}`}>{error || lockReason}</p>}
    </section>
  )
}

function PowerMeterNoiseSettings({ snapshot, active, pending, run, applied }: {
  snapshot: BackendSnapshot | null; active: boolean; pending: boolean; run: RunCommand; applied: boolean
}) {
  const meter = snapshot?.devices.powerMeter
  const noise = applied ? meter?.powerBackground : undefined
  const learning = Boolean(noise?.job)
  const [expanded, setExpanded] = useState(false)
  const controlsId = useId()
  const [confirmedZero, setConfirmedZero] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const lock = useRef(false)
  useEffect(() => { setConfirmedZero(false) }, [snapshot?.configuration?.powerMeterSerialNumber, meter?.running])
  async function command(cancel = false) {
    if (lock.current) return
    lock.current = true
    setBusy(true)
    setError("")
    try {
      if (cancel) await run("powerMeter.background.cancel", {}, false)
      else await run("powerMeter.background.learn", { confirmedDark: confirmedZero }, true)
      setConfirmedZero(false)
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure))
    } finally {
      lock.current = false
      setBusy(false)
    }
  }
  const status = !applied ? "保存设备后读取" : noise?.state === "尚未学习跳动量" ? "未学习" : noise?.state ?? "未学习"
  const saved = noise?.model && `已记住跳动量 ±${formatNumber(noise.model.recurrent_jump_w ?? noise.model.quantization_w, " W", 4)}`
  const savedStatus = `SN ${snapshot?.configuration?.powerMeterSerialNumber}：已记住反复跳动量`
  const open = expanded || learning
  return <section className="meter-noise" aria-label="功率计跳动噪声">
    <button type="button" className="meter-noise__line" aria-expanded={open} aria-controls={controlsId}
      aria-label="噪声学习" aria-disabled={learning || undefined} onClick={() => {
        if (learning) return
        setExpanded(!expanded)
        setConfirmedZero(false)
      }}>
      <span className="min-w-0">
        <span className="meter-setting-label" title="按探头 SN 保存反复跳动量，后续自动识别为噪声">噪声学习</span>
        <span role="status" className="meter-setting-note">
          {saved && status === savedStatus ? saved : [status, saved].filter(Boolean).join(" · ")}
        </span>
      </span>
      <ChevronRight className={open ? "rotate-90" : ""} />
    </button>
    <div id={controlsId} hidden={!open}>
      <div className="meter-noise__controls">
        {!learning && <label className="device-settings-checkbox">
          <input type="checkbox" disabled={!active || pending} checked={confirmedZero} onChange={event => setConfirmedZero(event.target.checked)} />
          已确认 0 A、无激光输出
        </label>}
        {learning
          ? <Button variant="outline" aria-disabled={busy || undefined} onClick={() => void command(true)}>取消学习</Button>
          : <Button variant="outline" disabled={!active || pending || !meter?.running || !confirmedZero} aria-disabled={busy || undefined}
              title={!meter?.running ? "请先开始功率采集" : "按探头 SN 保存跳动量"}
              onClick={() => void command()}>{noise?.model ? "重新学习 (20 s)" : "学习跳动量 (20 s)"}</Button>}
      </div>
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
    </div>
  </section>
}

function powerMeterOptionLabel(row: DeviceIdentity | undefined, original: string) {
  if (!row) return original
  const head = row.resource.match(/^OPHIR::USB::(.+)$/i)
  if (!head) return resourceLabel(row, original)
  return [row.conflict && "身份重复", row.name || "Ophir USB", `表头 ${head[1]}`, row.serial && `探头 ${row.serial}`].filter(Boolean).join(" · ")
}

function selectedMeterDriver(snapshot: BackendSnapshot | null, config: AppConfiguration) {
  return powerMeterIdentityForResource(
    snapshot?.devices.powerMeter, config.powerMeterResource, snapshot?.configuration?.powerMeterResource,
    { driverKind: config.powerMeterDriverKind, serialNumber: config.powerMeterSerialNumber },
  ).driverKind
}

export function PowerMeterSettingsForm({ snapshot, config, update, active, pending, run, mode = "auto" }: {
  snapshot: BackendSnapshot | null; config: AppConfiguration; update: UpdateConfig; active: boolean; pending: boolean; run: RunCommand
  mode?: "auto" | "manual"
}) {
  const meter = snapshot?.devices.powerMeter
  const resources = meter?.resources ?? []
  const driver = selectedMeterDriver(snapshot, config)
  const fieldBest = driver === "fieldbest"
  const smoothingId = useId()
  const smoothingHintId = useId()
  const selectedResource = config.powerMeterResource.trim()
  const meterIdentity = identityFor(meter, selectedResource)
  const selectedResourceAvailable = !meterIdentity?.conflict && resources.some((item) => powerMeterResourceValue(item) === selectedResource)
  const displayedResource = selectedResourceAvailable ? selectedResource : ""
  const selectResource = (resource: string) => {
    update("powerMeterResource", resource)
  }
  const zeroDisabled = !active || pending || meter?.running || !selectedResourceAvailable
  const resourceDisabled = !active || pending || Boolean(meter?.detecting || meter?.running)
  const smoothing = config.powerSmoothing ?? true
  const applied = selectedResource === powerMeterResourceValue(snapshot?.configuration?.powerMeterResource ?? "")
  return (
    <div className="meter-settings" data-running={Boolean(meter?.running)}>
      <div className="meter-settings__left">
        <Field label={<><SlidersHorizontal aria-hidden="true" />设备与校准</>} className="meter-settings__device">
          <DeviceResourceRow key={meterIdentity?.key ?? selectedResource} device="powerMeter" row={meterIdentity}
            missing={meter?.missingAlias} disabled={resourceDisabled} run={run}
            headerAction={<DeviceDetectButton detecting={meter?.detecting} disabled={resourceDisabled}
              onClick={() => run("device.refresh", { device: "powerMeter" }, true)} />}>
            <NativeSelect disabled={resourceDisabled} value={displayedResource} onChange={selectResource}>
              <option value="">{resources.length ? "请选择功率计" : "请点击识别"}</option>
              {resources.map((item) => {
                const resource = powerMeterResourceValue(item)
                const identity = identityFor(meter, resource)
                return <option key={item} value={resource} disabled={identity?.conflict} title={item}>{powerMeterOptionLabel(identity, item)}</option>
              })}
            </NativeSelect>
          </DeviceResourceRow>
        </Field>
        {fieldBest
          ? <p className="meter-setting-note">FieldBest 在表头设置波长和调零。读数以 W 显示，系数固定为 ×1。无探头 SN，无法使用系数方案和噪声学习。</p>
          : <PowerMeterProfileEditor embedded={Boolean(displayedResource && meterIdentity?.serial)} active={active} config={config} pending={pending} run={run} snapshot={snapshot} />}
        <div className="meter-settings__smoothing">
          <div>
            <label htmlFor={smoothingId} className="meter-setting-label"><AudioWaveform aria-hidden="true" />功率曲线平滑</label>
            <p id={smoothingHintId} className="meter-setting-note" title="不足 5 次时按实际次数取平均，原始读数和保存数据不变">最近 5 次取平均，仅影响显示</p>
          </div>
          <Switch.Root id={smoothingId} className="theme-switch" aria-describedby={smoothingHintId}
            checked={smoothing} onCheckedChange={checked => update("powerSmoothing", checked)}>
            <Switch.Thumb className="theme-switch__thumb" />
          </Switch.Root>
        </div>
        {!fieldBest && <PowerMeterNoiseSettings key={selectedResource} applied={applied} snapshot={snapshot} active={active} pending={pending} run={run} />}
      </div>
      <PowerMeterMonitor meter={meter} rows={snapshot?.measurements?.power} smoothing={smoothing} applied={applied}>
        {!fieldBest && <>
          <PowerMeterZeroStatus driver={driver} meter={applied ? meter : undefined} />
          <div className="meter-settings__zero">
            <Button aria-disabled={meter?.detecting || undefined} disabled={zeroDisabled} onClick={() => void run("powerMeter.setRelativeZero", { enabled: true }, true)} variant="outline">相对调零</Button>
            <Button aria-disabled={meter?.detecting || undefined} disabled={zeroDisabled} onClick={() => void run("powerMeter.setRelativeZero", { enabled: false }, true)} variant="outline">取消调零</Button>
          </div>
        </>}
        {mode === "auto" && <Button className="meter-settings__acquire" aria-disabled={meter?.detecting || undefined}
          disabled={!active || pending || (!meter?.running && !selectedResourceAvailable)}
          onClick={() => void (meter?.running ? run("powerMeter.stop") : run("powerMeter.start", {}, true))}
          variant={meter?.running ? "destructive" : "outline"}>
          {meter?.running ? <><Square fill="currentColor" />停止采集</> : <><Play />开始采集</>}
        </Button>}
      </PowerMeterMonitor>
    </div>
  )
}

function useDeviceDialogScrollLock(open: boolean) {
  useLayoutEffect(() => {
    if (!open) return
    const { body, documentElement: root } = document
    const previousOverflow = body.style.overflow
    const previousGutter = root.style.scrollbarGutter
    // Keep the existing gutter. Animating compensating padding shifts the
    // device cards for a frame, even with the reduced-motion 1ms transition.
    if (window.innerWidth > root.clientWidth && !getComputedStyle(root).scrollbarGutter.includes("stable")) {
      root.style.scrollbarGutter = "stable"
    }
    body.style.overflow = "hidden"
    return () => {
      body.style.overflow = previousOverflow
      root.style.scrollbarGutter = previousGutter
    }
  }, [open])
}

export function DeviceSettingsDialog({ kind, open, onClose, onSave, onScriptSelect, snapshot, config, update, active, pending, run, mode = "auto", panelEntryMode, station }: {
  station?: { name: string; controls?: ReactNode; warning: ReactNode; emergency: ReactNode }
  kind: DeviceSettingsKind; open: boolean; onClose: () => void; onSave: (patch?: Partial<AppConfiguration>) => Promise<void | false>; onScriptSelect?: (id: string) => void; snapshot: BackendSnapshot | null; config: AppConfiguration; update: UpdateConfig; active: boolean; pending: boolean; run: RunCommand; mode?: "auto" | "manual"
  panelEntryMode?: PanelEntryMode
}) {
  const [saving, setSaving] = useState(false)
  const [spectrumEdits, setSpectrumEdits] = useState<Partial<AppConfiguration>>({})
  const [spectrumError, setSpectrumError] = useState("")
  const commandLockRef = useRef(false)
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  useDeviceDialogScrollLock(open)

  useEffect(() => {
    if (!open) return
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const focusFrame = window.requestAnimationFrame(() => closeButtonRef.current?.focus())
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) onClose()
    }
    document.addEventListener("keydown", handleKeyDown)
    return () => {
      window.cancelAnimationFrame(focusFrame)
      previousFocus?.focus()
      document.removeEventListener("keydown", handleKeyDown)
    }
  }, [open])

  if (!open) return null
  const details = {
    powerSupply: { title: "电源设置", icon: <Power /> },
    powerMeter: { title: "功率计设置", icon: <Gauge /> },
    spectrometer: { title: "光谱仪设置", icon: <svg viewBox="0 0 32 24" fill="none" stroke="currentColor" strokeWidth="2.25" strokeLinecap="round">
      <path d="M1 21h5C14 21 12 3 16 3s2 18 10 18h5" />
    </svg> },
  }[kind]
  const stationPower = !!station && kind === "powerSupply"
  const manualPower = kind === "powerSupply" && !stationPower && mode === "manual"
  const spectrumDraft = { ...config, ...spectrumEdits }
  const editSpectrum: UpdateConfig = (key, value) => {
    setSpectrumError("")
    if (key === "spectrometerResource") update(key, value)
    else setSpectrumEdits(current => ({ ...current, [key]: value }))
  }
  const saveSpectrum = async () => {
    const error = spectrumSettingsError(spectrumDraft)
    if (error) throw new Error(error)
    if (await onSave(spectrumEdits) === false) return false
    setSpectrumEdits({})
    setSpectrumError("")
    return true
  }
  const handleSave = async () => {
    if (!active || saving || pending || commandLockRef.current || snapshot?.devices[kind]?.detecting) return
    commandLockRef.current = true
    setSaving(true)
    try {
      if (kind === "spectrometer" ? await saveSpectrum() : await onSave() !== false) onClose()
    } catch (reason) {
      if (kind !== "spectrometer") throw reason
      setSpectrumError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      commandLockRef.current = false
      setSaving(false)
    }
  }

  const runDialogCommand: RunCommand = async (...args) => {
    if (commandLockRef.current || pending || snapshot?.devices[kind]?.detecting) return
    commandLockRef.current = true
    try {
      if (kind === "spectrometer") {
        setSpectrumError("")
        // Apply the draft once before starting. Discovery and stop never
        // commit partially edited specifications or wait for validation.
        if (args[0] === "spectrometer.start" && Object.keys(spectrumEdits).length) {
          if (!await saveSpectrum()) return
          return await run("spectrometer.start", {}, false)
        }
      }
      return await run(...args)
    } catch (reason) {
      if (kind !== "spectrometer") throw reason
      setSpectrumError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      commandLockRef.current = false
    }
  }

  return (
    <DialogPortal>
      <div className="dialog-overlay device-settings-overlay motion-overlay-enter" data-aging-panel={stationPower ? "power" : undefined} onMouseDown={(event) => { if (event.target === event.currentTarget) onClose() }}>
        <div aria-labelledby={`${kind}-settings-title`} aria-modal="true" className="device-settings-dialog motion-dialog-enter" data-kind={kind} data-mode={mode} role="dialog">
          <div className="device-settings-dialog__header">
            <div className="device-settings-dialog__identity">
              <div className="device-settings-dialog__icon" aria-hidden="true">{details.icon}</div>
              <h2 className="device-settings-dialog__title" id={`${kind}-settings-title`}>
                {station && station.name + " · "}{details.title}
              </h2>
            </div>
            <button aria-label="关闭设置弹窗" className="device-settings-dialog__close" onClick={onClose} ref={closeButtonRef} type="button"><X className="size-[18px]" /></button>
          </div>
          <div className="device-settings-dialog__body" {...busyInteraction(() => commandLockRef.current || pending || saving || Boolean(snapshot?.devices[kind]?.detecting))}>
            {kind === "powerSupply" && <PowerSupplySettingsForm active={active} config={config} mode={mode} stationPower={stationPower} onScriptSelect={onScriptSelect} panelEntryMode={panelEntryMode} pending={false} run={runDialogCommand} snapshot={snapshot} update={update} />}
            {kind === "powerMeter" && <PowerMeterSettingsForm active={active} config={config} mode={mode} pending={false} run={runDialogCommand} snapshot={snapshot} update={update} />}
            {kind === "spectrometer" && <SpectrometerSettingsForm active={active} config={spectrumDraft} run={runDialogCommand} snapshot={snapshot} update={editSpectrum} />}
            {station?.controls}
            {station?.warning}
          </div>
          <div className="device-settings-dialog__footer">
            {station?.emergency ?? (kind === "powerSupply" && <p className="device-settings-dialog__hint">{manualPower ? "电压、电流和输出开关位于主页面" : "修改内容将保存到当前测试配置"}</p>)}
            {kind === "spectrometer" && spectrumError && <p role="alert" className="text-sm text-destructive">{spectrumError}</p>}
            {stationPower && <p className="device-settings-dialog__hint">{config.powerSupplyKind === "ch341" ? "保存设置不会开启输出" : "保存设置不会下发电压"}</p>}
            <div className="device-settings-dialog__actions">
              <Button className="device-settings-dialog__cancel" onClick={onClose} variant="outline"><span className="device-settings-button__label">关闭</span></Button>
              <Button aria-busy={saving} aria-disabled={!active || pending || saving || snapshot?.devices[kind]?.detecting} className="device-settings-dialog__save" disabled={!active || saving} onClick={() => void handleSave()}><span className="device-settings-button__label">{saving ? "保存中…" : "保存设置"}</span></Button>
            </div>
          </div>
        </div>
      </div>
    </DialogPortal>
  )
}

export function PowerMeterProfileDialog({
  open,
  onClose,
  snapshot,
  config,
  active,
  pending,
  run,
}: {
  open: boolean
  onClose: () => void
  snapshot: BackendSnapshot | null
  config: AppConfiguration
  active: boolean
  pending: boolean
  run: RunCommand
}) {
  const commandLockRef = useRef(false)
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  useDeviceDialogScrollLock(open)

  useEffect(() => {
    if (!open) return
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const focusFrame = window.requestAnimationFrame(() => closeButtonRef.current?.focus())
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) onClose()
    }
    document.addEventListener("keydown", handleKeyDown)
    return () => {
      window.cancelAnimationFrame(focusFrame)
      previousFocus?.focus()
      document.removeEventListener("keydown", handleKeyDown)
    }
  }, [open, onClose])

  if (!open) return null

  const runDialogCommand: RunCommand = async (...args) => {
    if (commandLockRef.current || pending) return
    commandLockRef.current = true
    try {
      return await run(...args)
    } finally {
      commandLockRef.current = false
    }
  }

  return (
    <DialogPortal>
      <div
        className="dialog-overlay motion-overlay-enter"
        onMouseDown={(event) => {
          if (event.target === event.currentTarget) onClose()
        }}
      >
        <div
          aria-labelledby="power-meter-profile-dialog-title"
          aria-modal="true"
          className="device-settings-dialog motion-dialog-enter"
          data-kind="powerMeter"
          role="dialog"
        >
          <div className="device-settings-dialog__header">
            <div className="device-settings-dialog__identity">
              <div className="device-settings-dialog__icon">
                <SlidersHorizontal className="size-5" />
              </div>
              <div className="min-w-0">
                <h2 className="device-settings-dialog__title" id="power-meter-profile-dialog-title">
                  功率计系数方案
                </h2>
              </div>
            </div>
            <button
              aria-label="关闭系数方案弹窗"
              className="device-settings-dialog__close"
              onClick={onClose}
              ref={closeButtonRef}
              type="button"
            >
              <X className="size-[18px]" />
            </button>
          </div>
          <div className="device-settings-dialog__body">
            <PowerMeterProfileEditor
              active={active}
              config={config}
              pending={pending}
              run={runDialogCommand}
              snapshot={snapshot}
            />
          </div>
          <div className="device-settings-dialog__footer">
            <p className="device-settings-dialog__hint">
              切换或保存方案后立即生效
            </p>
            <div className="device-settings-dialog__actions">
              <Button className="min-w-[80px]" onClick={onClose} variant="default">
                完成
              </Button>
            </div>
          </div>
        </div>
      </div>
    </DialogPortal>
  )
}

export function TestScriptDialog({ config, update, active, pending, onClose, onSave, snapshot = null }: {
  config: AppConfiguration
  update: UpdateConfig
  active: boolean
  pending: boolean
  onClose: () => void
  onSave: () => Promise<void>
  snapshot?: BackendSnapshot | null
}) {
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  const dialogRef = useRef<HTMLDivElement>(null)
  const saveLockRef = useRef(false)
  const onCloseRef = useRef(onClose)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState("")
  const [draft, setDraft] = useState(() => ({ ...config }))
  const timedAging = draft.selectedScriptId === "timed-aging"
  onCloseRef.current = onClose

  useEffect(() => {
    const body = document.body
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const previousOverflow = body.style.overflow
    const previousPaddingRight = body.style.paddingRight
    const focusFrame = window.requestAnimationFrame(() => closeButtonRef.current?.focus())
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return
      if (event.key === "Escape" && !saveLockRef.current) {
        event.preventDefault()
        onCloseRef.current()
      }
      if (event.key === "Tab") {
        const controls = Array.from(dialogRef.current?.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), [tabindex="0"]') ?? []).filter((element) => element.getClientRects().length > 0)
        const first = controls[0]
        const last = controls[controls.length - 1]
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault()
          last?.focus()
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault()
          first?.focus()
        }
      }
    }
    const scrollbarWidth = window.innerWidth - document.documentElement.clientWidth
    body.style.overflow = "hidden"
    const hasStableScrollbarGutter = getComputedStyle(document.documentElement).scrollbarGutter.includes("stable")
    if (scrollbarWidth > 0 && !hasStableScrollbarGutter) body.style.paddingRight = `${scrollbarWidth}px`
    document.addEventListener("keydown", handleKeyDown)
    return () => {
      body.style.overflow = previousOverflow
      body.style.paddingRight = previousPaddingRight
      window.cancelAnimationFrame(focusFrame)
      previousFocus?.focus()
      document.removeEventListener("keydown", handleKeyDown)
    }
  }, [])

  const updateDraft = <K extends keyof typeof draft>(key: K, value: (typeof draft)[K]) => {
    setDraft((current) => ({ ...current, [key]: value }))
  }

  const handleSave = async () => {
    if (saveLockRef.current || pending || !active) return
    saveLockRef.current = true
    setSaving(true)
    try {
      const scheduleError = timedAging && agingSummary(draft).error
      if (scheduleError) throw new Error(scheduleError)
      const keys = ["selectedScriptId", "agingRecordMinutes", "agingSchedule", "currentPlanMode", "initialCurrentA", "targetCurrentA", "currentStepA", "customCurrentPoints", "pointTimeoutS", "rampDownStepA", "rampDownIntervalS"] as const
      for (const key of keys) update(key, draft[key])
      await onSave()
      onClose()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      saveLockRef.current = false
      setSaving(false)
    }
  }

  return (
    <DialogPortal>
      <div className="dialog-overlay motion-overlay-enter" onMouseDown={(event) => { if (event.target === event.currentTarget && !saving) onClose() }}>
        <div {...busyInteraction(() => saveLockRef.current)} aria-busy={saving} aria-labelledby="test-script-title" aria-modal="true" className="device-settings-dialog test-script-dialog motion-dialog-enter" ref={dialogRef} role="dialog">
          <div className="device-settings-dialog__header">
            <div className="device-settings-dialog__identity">
              <div className="device-settings-dialog__icon"><Settings className="size-5" /></div>
              <div className="min-w-0">
                <h2 className="device-settings-dialog__title" id="test-script-title">编辑测试设置</h2>
                <p className="device-settings-dialog__description">{timedAging ? "老化模式只使用电源和功率计" : "光谱指标请在光谱仪设置中修改"}</p>
              </div>
            </div>
            <button aria-label="关闭设置弹窗" className="device-settings-dialog__close" aria-disabled={saving} onClick={onClose} ref={closeButtonRef} type="button"><X className="size-[18px]" /></button>
          </div>
          <div className="device-settings-dialog__body">
            <fieldset {...busyInteraction(pending)} disabled={!active} className="min-w-0" aria-disabled={saving}>
              <TestScriptSettingsForm active={active} config={draft} pending={false} snapshot={snapshot} update={updateDraft} />
            </fieldset>
            {error && <p className="mt-3 text-xs text-destructive" role="alert">保存失败：{error}</p>}
          </div>
          <div className="device-settings-dialog__footer">
            <p className="device-settings-dialog__hint">{timedAging ? "下电后将功率记录保存到 Excel" : "脚本参数保存到当前测试配置"}</p>
            <div className="device-settings-dialog__actions">
              <Button className="device-settings-dialog__cancel" aria-disabled={saving} onClick={onClose} variant="outline">取消</Button>
              <Button aria-busy={saving} className="device-settings-dialog__save" disabled={!active} aria-disabled={pending || saving || !active} onClick={() => void handleSave()}>{saving ? "保存中…" : "保存设置"}</Button>
            </div>
          </div>
        </div>
      </div>
    </DialogPortal>
  )
}

export function currentInputMaximum(config: AppConfiguration, snapshot: BackendSnapshot | null): number | undefined {
  const connectedKind = snapshot?.devices.powerSupply.connected
    ? snapshot.configuration?.powerSupplyKind ?? config.powerSupplyKind
    : config.powerSupplyKind
  if (connectedKind === "az") return AZ_MAX_CURRENT_A
  if (connectedKind === "cotek") return COTEK_MAX_CURRENT_A
  if (connectedKind === "ch341") return I2C_CURRENT_LIMIT_A
  return connectedKind === "ru" && snapshot?.configuration?.powerSupplyKind === "ru"
    ? snapshot.devices.powerSupply.maximumCurrentA ?? undefined : undefined
}

export function updatePowerSupplyKind(config: AppConfiguration, update: UpdateConfig, kind: AppConfiguration["powerSupplyKind"]) {
  if (config.selectedScriptId === "aging" && kind !== "ch341") return
  update("powerSupplyKind", kind)
  if (kind === "cotek" || kind === "az") update("setCurrentA", 0)
  if (kind !== "ch341") return
  update("setCurrentA", Math.min(config.setCurrentA, I2C_CURRENT_LIMIT_A))
  update("initialCurrentA", Math.min(config.initialCurrentA, I2C_CURRENT_LIMIT_A))
  update("targetCurrentA", Math.min(config.targetCurrentA, I2C_CURRENT_LIMIT_A))
  update("currentStepA", Math.min(config.currentStepA, I2C_CURRENT_LIMIT_A))
  update("customCurrentPoints", config.customCurrentPoints.map((point) => ({
    ...point,
    currentA: Math.min(point.currentA, I2C_CURRENT_LIMIT_A),
  })))
  update("rampDownStepA", Math.min(config.rampDownStepA, I2C_CURRENT_LIMIT_A))
}
