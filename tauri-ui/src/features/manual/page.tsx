import { identityFor, resourceLabel } from "@/lib/device-identity"
import { PanelPointControls } from "./panel-point-controls"
import { Button } from "@/components/ui/button"
import { PowerMeterZeroStatus } from "@/features/devices/power-meter-zero-status"
import { TecDeviceCard } from "@/features/devices/tec-control"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Label } from "@/components/ui/label"
import { NumericReadout } from "@/components/numeric-readout"
import { CouplingCurrentControls, PowerCouplingView } from "@/components/power-coupling-view"
import { PowerEfficiencyChart, PowerRealtimeChart, SpectrumRealtimeChart } from "@/features/charts/realtime"
import { configurationsEqual, UpdateConfig } from "@/features/configuration/model"
import { currentInputMaximum, LpowerOutputControls, DeviceSettingsDialog, DeviceSettingsKind, selectedPowerMeterRevision } from "@/features/devices/settings"
import { formatFixedNumber, formatNumber, formatTrimmedNumber, NumberInput, RealtimeMetricCards, RealtimePowerReadout, RunCommand, StatusDot } from "@/features/shared/controls"
import { sameDeviceSnapshot, sameMeasurements, sameTecSnapshot } from "@/features/shared/snapshot-equality"
import { type AppConfiguration, type BackendSnapshot } from "@/lib/backend"
import { type CurveLineStyle, type LatestPointMarkerStyle } from "@/lib/appearance"
import { powerMeterCoefficientLibraryForResource, powerMeterProfileForResource, powerMeterResourceValue } from "@/lib/power-meter-resource"
import { AZ_MAX_VOLTAGE_V, COTEK_MAX_VOLTAGE_V, serialPowerSupply, XFR_MAX_VOLTAGE_V } from "@/lib/power-supply"
import { ChevronRight, Gauge, Play, Power, Radio, Square } from "lucide-react"
import { memo, useEffect, useRef, useState } from "react"
import "./current-controls.css"

export const ManualPage = memo(function ManualPage({
  snapshot,
  config,
  update,
  active,
  pending,
  run,
  saveConfiguration,
  onNotify,
  powerCouplingOpen = false,
  curveLineStyle = "solid",
  latestPointMarkerStyle = "point",
}: {
  snapshot: BackendSnapshot | null
  config: AppConfiguration
  update: UpdateConfig
  active: boolean
  pending: boolean
  run: RunCommand
  saveConfiguration?: (patch?: Partial<AppConfiguration>) => Promise<void>
  onNotify?: (notice: { level?: "error" | "info" | "warning"; title: string; message: string; durationMs?: number }) => void
  powerCouplingOpen?: boolean
  curveLineStyle?: CurveLineStyle
  latestPointMarkerStyle?: LatestPointMarkerStyle
}) {
  const psu = snapshot?.devices.powerSupply
  const measuredCurrentA = psu?.connected ? psu.outputCurrentA : null
  const measuredVoltageV = psu?.connected ? psu.outputVoltageV : null
  const meter = snapshot?.devices.powerMeter
  const spectrum = snapshot?.devices.spectrometer
  const powerMeterResources = meter?.resources ?? []
  const selectedPowerMeterResource = config.powerMeterResource.trim()
  const selectedPowerMeterResourceAvailable = !identityFor(meter, selectedPowerMeterResource)?.conflict && powerMeterResources.some((item) => powerMeterResourceValue(item) === selectedPowerMeterResource)
  const displayedPowerMeterResource = selectedPowerMeterResourceAvailable ? resourceLabel(identityFor(meter, selectedPowerMeterResource), selectedPowerMeterResource) : ""
  const [openSettings, setOpenSettings] = useState<DeviceSettingsKind | null>(null)
  const powerMeterLibrary = powerMeterCoefficientLibraryForResource(
    meter,
    config.powerMeterResource,
    snapshot?.configuration?.powerMeterResource,
  )
  const selectedRevision = selectedPowerMeterRevision(powerMeterLibrary)
  const meterProfile = powerMeterProfileForResource(meter?.resourceProfiles, selectedPowerMeterResource)
  const meterDriver = meterProfile?.driverKind ?? config.powerMeterDriverKind
  const fieldBest = meterDriver === "fieldbest"
  const softwareGain = selectedRevision?.softwareGain ?? meterProfile?.softwareGain ?? config.softwareGain
  const wavelengthNm = selectedRevision?.wavelengthNm ?? config.powerMeterWavelengthNm
  const spectrometerResources = spectrum?.resources ?? []
  const selectedSpectrometerResourceAvailable = spectrometerResources.includes(config.spectrometerResource)
  const displayedSpectrometerResource = selectedSpectrometerResourceAvailable ? config.spectrometerResource : ""
  const manualControlsAllowed = snapshot?.safety.manualControlsAllowed === true
  const capture = snapshot?.manualTest?.capture
  const [panelMode, setPanelMode] = useState<boolean | null>(null)
  const showPanelInputs = !psu?.connected && (panelMode ?? (capture?.source === "panel"))
  const commandLockRef = useRef(false)
  const [applyingCurrent, setApplyingCurrent] = useState(false)
  const [applyingVoltage, setApplyingVoltage] = useState(false)
  const [closingOutput, setClosingOutput] = useState(false)
  // Readback updates do not replace the operator's draft. Explicit output
  // toggles reset it to zero along with the hardware setpoint.
  const serial = serialPowerSupply(config.powerSupplyKind)
  const targetKey = JSON.stringify([snapshot?.backend.runtimeId, config.powerSupplyKind,
    serial ? config[serial.resourceKey] : config.ch341SelectedLocationPath, config.powerSupplyKind === "az" ? config.azAddress : null])
  const [targetDraft, setTargetDraft] = useState<{ key: string; value: number } | null>(null)
  const targetCurrentA = targetDraft?.key === targetKey ? targetDraft.value : config.setCurrentA
  const setTargetCurrentA = (value: number) => setTargetDraft({ key: targetKey, value })
  const currentCommand = snapshot?.manualTest?.currentCommand
  const powerStopping = currentCommand?.stopping === true
  const shutdownUnconfirmed = (!serial || serial.confirmedShutdown)
    && snapshot?.safety.shutdown.requested === true && !snapshot.safety.shutdown.confirmed
  const outputNeedsClosing = Boolean(psu?.outputEnabled || shutdownUnconfirmed)
  const currentControlReady = Boolean(active && manualControlsAllowed && psu?.connected && !psu.detecting &&
    !closingOutput && !powerStopping && !shutdownUnconfirmed && psu.outputEnabled)
  const canApplyCurrent = currentControlReady && !applyingCurrent
  const maximumCurrentA = currentInputMaximum(config, snapshot)
  const voltageKey = serial?.voltageKey ?? "tdkVoltageV"
  const azSupply = config.powerSupplyKind === "az"
  const canApplyVoltage = Boolean((!azSupply || !psu?.outputEnabled) && config.powerSupplyKind !== "ch341" && active && manualControlsAllowed &&
    psu?.connected && !psu.detecting && !applyingVoltage && !closingOutput && !powerStopping && !shutdownUnconfirmed)
  useEffect(() => {
    if (!manualControlsAllowed) {
      setOpenSettings(null)
    }
  }, [manualControlsAllowed])

  const runManualCommand: RunCommand = async (...args) => {
    // Keep the shared command lock without flashing every device control into
    // its unavailable style. Hardware/workflow readiness still disables them.
    if (!manualControlsAllowed || powerStopping || commandLockRef.current || pending) return
    commandLockRef.current = true
    if (args[0] === "powerSupply.setOutput" && (config.powerSupplyKind !== "ch341" || !args[1]?.enabled)) setTargetCurrentA(0)
    try {
      return await run(...args)
    } finally {
      commandLockRef.current = false
    }
  }

  const applyCurrent = async (currentA = targetCurrentA) => {
    if (!canApplyCurrent || pending || commandLockRef.current) return
    setApplyingCurrent(true)
    try {
      await runManualCommand("powerSupply.setCurrent", { currentA }, true)
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : String(reason)
      onNotify?.({ level: "error", title: "电流未设置", message })
      return message
    } finally {
      setApplyingCurrent(false)
    }
  }

  const closeOutput = async () => {
    if (!active || !manualControlsAllowed || !psu?.connected || pending || powerStopping || closingOutput || commandLockRef.current) return
    setClosingOutput(true)
    try {
      await runManualCommand("powerSupply.setOutput", { enabled: false })
    } catch (reason) {
      onNotify?.({ level: "error", title: "关闭输出未确认", message: reason instanceof Error ? reason.message : String(reason) })
    } finally {
      setClosingOutput(false)
    }
  }

  const applyVoltage = async () => {
    if (!canApplyVoltage || pending || commandLockRef.current) return
    setApplyingVoltage(true)
    try {
      await runManualCommand("powerSupply.setVoltage", { voltageV: config[voltageKey] }, true)
    } catch (reason) {
      onNotify?.({ level: "error", title: "电压未设置", message: reason instanceof Error ? reason.message : String(reason) })
    } finally {
      setApplyingVoltage(false)
    }
  }

  const handleSaveSettings = async (patch?: Partial<AppConfiguration>) => {
    if (!saveConfiguration) return
    try {
      await saveConfiguration(patch)
    } catch (reason) {
      onNotify?.({
        level: "error",
        title: "保存失败",
        message: reason instanceof Error ? reason.message : String(reason),
      })
      throw reason
    }
  }

  const isPsuActive = Boolean(psu?.connected || psu?.outputEnabled)
  const isMeterActive = Boolean(meter?.running)
  const isSpectrumActive = Boolean(spectrum?.running)
  const serialLabel = serial?.optionLabel
  const serialResourceLabel = serial ? config[serial.resourceKey].trim() || "未选串口" : ""
  const supplyName = identityFor(psu, serial ? config[serial.resourceKey] : config.ch341SelectedLocationPath, config.powerSupplyKind, config.azAddress)?.name
  const psuIdentitySummary = azSupply
    ? serialResourceLabel.replace(/^ASRL(\d+)::INSTR$/i, "COM$1") + " · 地址 " + config.azAddress.toString(16).toUpperCase()
    : config.powerSupplyKind === "cotek"
    ? `COTEK · ${serialResourceLabel.replace(/^ASRL(\d+)::INSTR$/i, "COM$1")}`
    : serial
    ? (serialResourceLabel === serialLabel ? serialResourceLabel : `${serialLabel} · ${serialResourceLabel}`)
    : (config.ch341SelectedLocationPath ? `CH341 I²C · ${config.ch341SelectedLocationPath}` : "CH341 I²C · 自动分配")

  return (
    <div aria-busy={pending} className="manual-page flex min-h-0 flex-1 flex-col gap-3">
      {!manualControlsAllowed && (
        <div className="rounded-lg border border-[color-mix(in_srgb,var(--app-warning)_40%,transparent)] bg-[var(--app-warning-soft)] px-4 py-3 text-sm text-foreground" role="status">
          <p className="font-semibold text-[var(--app-warning)]">手动控制已锁定</p>
          <p className="mt-1 text-xs text-muted-foreground">硬件控制权由自动测试持有。请返回自动测试，执行“结束并安全下电”后再操作设备。</p>
        </div>
      )}
      <fieldset aria-disabled={!manualControlsAllowed} className="contents" disabled={!manualControlsAllowed}>
      <section className="manual-device-grid shrink-0" aria-label="手动测试设备卡片">
        <Card size="sm" className="manual-device-card manual-device-card--power shadow-none">
          <CardHeader
            aria-label="电源控制"
            aria-disabled={!active || !manualControlsAllowed || pending}
            data-unavailable={!active || !manualControlsAllowed}
            className="manual-device-card__header flex flex-row items-center justify-between"
            onClick={() => {
              if (active && manualControlsAllowed && !pending) {
                setOpenSettings("powerSupply")
              }
            }}
            onKeyDown={(e) => {
              if ((e.key === "Enter" || e.key === " ") && active && manualControlsAllowed && !pending) {
                e.preventDefault()
                setOpenSettings("powerSupply")
              }
            }}
            role="button"
            tabIndex={active && manualControlsAllowed && !pending ? 0 : -1}
            title="点击进入电源设置"
          >
            <div className="flex shrink-0 items-center gap-2 min-w-0">
              <CardTitle className="text-sm font-semibold shrink-0">电源控制</CardTitle>
              <Power className={`size-4 transition-colors ${isPsuActive ? "text-primary" : "text-muted-foreground"}`} />
            </div>
            <div className="manual-device-card__header-summary">
              <span className="manual-device-card__identity truncate font-medium text-xs" title={azSupply ? `${serialLabel} · ${psuIdentitySummary}` : config.powerSupplyKind === "cotek" ? `${serialLabel} · ${serialResourceLabel} · 地址 ${config.cotekAddress}` : psuIdentitySummary}>
                {supplyName ? supplyName + " · " : ""}{psuIdentitySummary}
              </span>
              <span className="manual-device-card__state shrink-0 flex items-center gap-1.5 text-xs text-muted-foreground">
                <StatusDot state={shutdownUnconfirmed ? "error" : psu?.detecting ? "connecting" : psu?.connected ? "connected" : "disconnected"} />
                {shutdownUnconfirmed || (psu?.connected && psu.outputEnabled === null) ? "输出状态未确认" : psu?.detecting ? "识别中" : psu?.outputEnabled ? "输出中" : psu?.connected ? "已连接" : "未连接"}
              </span>
            </div>
            <ChevronRight className="manual-device-card__chevron size-4" />
          </CardHeader>
          <CardContent className="manual-control-content manual-device-card__content">

            <div className="manual-device-card__body">
              {showPanelInputs ? <PanelPointControls
                capture={capture}
                enabled={active && manualControlsAllowed && !pending && !powerStopping && !shutdownUnconfirmed}
                meterRunning={Boolean(meter?.running && meter.ready !== false)}
                hasSn={Boolean(config.sn.trim())}
                run={runManualCommand}
              /> : <>
              <div className="manual-tdk-actions manual-power-parameters" data-serial={config.powerSupplyKind !== "ch341"}>
                {config.powerSupplyKind !== "ch341" && <div className="manual-power-setpoint">
                  <Label className="text-xs font-normal text-muted-foreground" htmlFor="manual-psu-voltage">设置电压 (V)</Label>
                  <NumberInput className="h-9" disabled={!canApplyVoltage} id="manual-psu-voltage" min={0} max={azSupply ? AZ_MAX_VOLTAGE_V : config.powerSupplyKind === "cotek" ? COTEK_MAX_VOLTAGE_V : config.powerSupplyKind === "xfr" ? XFR_MAX_VOLTAGE_V : undefined} onChange={(value) => update(voltageKey, value)} step="0.1" value={config[voltageKey]} />
                  <Button aria-busy={applyingVoltage} aria-disabled={pending || !canApplyVoltage} className="manual-action-button manual-action-button--voltage h-9 text-sm font-medium" disabled={!canApplyVoltage} onClick={() => void applyVoltage()} variant="outline"><span className="manual-device-button__label">设置电压</span></Button>
                </div>}
                <div className="manual-power-setpoint">
                  <Label className="text-xs font-normal text-muted-foreground" htmlFor="manual-psu-current">
                    设置电流 (A)
                  </Label>
                  {/* Keep the caret after Ctrl+Enter; applyCurrent locks duplicate commands. */}
                  <NumberInput
                    className="h-9"
                    disabled={!active || powerStopping || shutdownUnconfirmed || (config.powerSupplyKind !== "ch341" && (!psu?.connected || !psu.outputEnabled))}
                    id="manual-psu-current"
                    max={maximumCurrentA}
                    min={0}
                    onChange={setTargetCurrentA}
                    onConfirm={(value) => void applyCurrent(value)}
                    step="1"
                    horizontalStep="0.1"
                    value={targetCurrentA}
                  />
                  <Button aria-busy={applyingCurrent} aria-disabled={pending || !canApplyCurrent} className="manual-action-button manual-action-button--current h-9 text-sm font-medium" disabled={!canApplyCurrent} onClick={() => void applyCurrent()} variant="outline">
                    <span className="manual-device-button__label">设置电流</span>
                  </Button>
                </div>
              </div>
              <div className="manual-tdk-actions manual-power-actions" data-serial={config.powerSupplyKind !== "ch341"} role="group" aria-label="电源操作">
                {(() => {
                  const port = psu?.ch341?.ports?.find((item) => item.locationPath === config.ch341SelectedLocationPath)
                  const ch341Ready = Boolean(port?.online && psu?.ch341?.discoveryState === "ready")
                  const serialSupply = config.powerSupplyKind !== "ch341"
                  const label = psu?.connected ? "安全断开" : serialSupply
                    ? azSupply ? "连接格平" : `连接 ${config.powerSupplyKind.toUpperCase()}`
                    : port?.online ? `连接 Device ${port.deviceIndex}` : "连接电源"
                  return <Button
                    className={`manual-action-button manual-action-button--disconnect h-9 text-sm font-medium ${psu?.connected ? "power-settings-disconnect" : ""}`}
                    disabled={!active || psu?.detecting || powerStopping || (serialSupply ? Boolean(psu?.outputEnabled) : !psu?.connected && !ch341Ready)}
                    onClick={() => void runManualCommand(psu?.connected ? "powerSupply.disconnect" : "powerSupply.connect", {}, true)}
                    variant={psu?.connected ? "destructive" : "default"}
                  ><span className="manual-device-button__label">{label}</span></Button>
                })()}
                {config.powerSupplyKind === "ch341" ? (
                  <LpowerOutputControls disabled={!active || !psu?.connected || powerStopping || closingOutput}
                    shutdownUnconfirmed={Boolean(shutdownUnconfirmed)} outputEnabled={psu?.outputEnabled}
                    onChange={(enabled) => enabled ? runManualCommand("powerSupply.setOutput", { enabled }) : closeOutput()} />
                ) : <>
                  <Button
                    className="manual-action-button manual-action-button--output h-9 text-sm font-medium"
                    disabled={!active || psu?.detecting || !psu?.connected || powerStopping || closingOutput}
                    onClick={() => outputNeedsClosing ? void closeOutput() : void runManualCommand("powerSupply.setOutput", { enabled: true }, true)}
                    variant={outputNeedsClosing ? "destructive" : "outline"}
                  ><span className="manual-device-button__label">{closingOutput ? "关闭中…" : outputNeedsClosing ? "关闭输出" : "开启输出"}</span></Button>
                </>}
              </div>
              <div className="manual-power-readouts text-muted-foreground" aria-label="电源反馈读数">
                <span>输出电压： <span data-measurement="outputVoltageV" data-available={measuredVoltageV != null && Number.isFinite(measuredVoltageV)}><NumericReadout value={formatNumber(measuredVoltageV, "", azSupply ? 3 : 2)} /></span> V</span>
                <span className={shutdownUnconfirmed ? "manual-power-measurement--unconfirmed" : undefined}>输出电流： <span data-measurement="outputCurrentA" data-available={measuredCurrentA != null && Number.isFinite(measuredCurrentA)}><NumericReadout value={config.powerSupplyKind === "ch341" ? formatNumber(measuredCurrentA, "", 2) : formatFixedNumber(measuredCurrentA, shutdownUnconfirmed || azSupply ? 3 : config.powerSupplyKind === "cotek" ? 2 : 1)} /></span> A</span>
              </div>
              </>}
            </div>
          </CardContent>
        </Card>

        <Card size="sm" className="manual-device-card manual-device-card--acquisition manual-device-card--power-meter shadow-none">
          <CardHeader
            aria-label="功率计"
            aria-disabled={!active || !manualControlsAllowed || pending}
            data-unavailable={!active || !manualControlsAllowed}
            className="manual-device-card__header flex flex-row items-center justify-between"
            onClick={() => {
              if (active && manualControlsAllowed && !pending) {
                setOpenSettings("powerMeter")
              }
            }}
            onKeyDown={(e) => {
              if ((e.key === "Enter" || e.key === " ") && active && manualControlsAllowed && !pending) {
                e.preventDefault()
                setOpenSettings("powerMeter")
              }
            }}
            role="button"
            tabIndex={active && manualControlsAllowed && !pending ? 0 : -1}
            title="点击进入功率计设置"
          >
            <div className="flex shrink-0 items-center gap-2 min-w-0">
              <CardTitle className="text-sm font-semibold shrink-0">功率计</CardTitle>
              <Gauge className={`size-4 transition-colors ${isMeterActive ? "text-primary" : "text-muted-foreground"}`} />
            </div>
            <div className="manual-device-card__header-summary">
              <span className="manual-device-card__identity truncate font-medium text-xs" title={displayedPowerMeterResource || meter?.detail || "未选串口"}>
                {displayedPowerMeterResource || meter?.detail || "未选串口"}
              </span>
              <span className="manual-device-card__state shrink-0 flex items-center gap-1.5 text-xs text-muted-foreground">
                <StatusDot state={meter?.detecting ? "connecting" : meter?.running ? "connected" : selectedPowerMeterResourceAvailable ? "ready" : "disconnected"} />
                {meter?.detecting ? "识别中" : meter?.running ? "采集中" : selectedPowerMeterResourceAvailable ? "就绪" : "未连接"}
              </span>
            </div>
            <ChevronRight className="manual-device-card__chevron size-4" />
          </CardHeader>
          <CardContent className="manual-control-content manual-device-card__content">

            <div className="manual-device-card__body">
              <div className="manual-acquisition-profile">
                <span>当前方案</span>
                <strong title={selectedRevision?.name}>{fieldBest ? "FieldBest 表头读数" : selectedRevision?.name ?? "未选择"}{selectedRevision ? ` · v${selectedRevision.version}` : ""}</strong>
              </div>
              <dl className="manual-acquisition-metrics">
                <div><dt>功率系数</dt><dd>×{formatTrimmedNumber(softwareGain, 4)}</dd></div>
                <div><dt>校准波长</dt><dd>{fieldBest ? "见表头" : wavelengthNm != null ? <>{formatTrimmedNumber(wavelengthNm, 1)}<span>nm</span></> : "待补充"}</dd></div>
              </dl>
              <PowerMeterZeroStatus driver={meterDriver} meter={meter} presentation="summary" />
            </div>

            <div className="manual-device-card__footer">
              <Button
                className={`h-9 transition-colors text-sm font-medium ${meter?.running ? "btn-running-pulse" : ""}`}
                disabled={!active || meter?.detecting || (!meter?.running && !selectedPowerMeterResourceAvailable)}
                onClick={() => void (meter?.running ? runManualCommand("powerMeter.stop") : runManualCommand("powerMeter.start", {}, true))}
                variant={meter?.running ? "destructive" : "default"}
              >
                {meter?.running ? <Square className="size-3.5 mr-1.5" /> : <Play className="size-3.5 mr-1.5" />}
                <span className="manual-device-button__label">{meter?.running ? "停止采集" : "开始采集"}</span>
              </Button>
            </div>
          </CardContent>
        </Card>

        <Card size="sm" className="manual-device-card manual-device-card--acquisition manual-device-card--spectrometer shadow-none">
          <CardHeader
            aria-label="光谱仪"
            aria-disabled={!active || !manualControlsAllowed || pending}
            data-unavailable={!active || !manualControlsAllowed}
            className="manual-device-card__header flex flex-row items-center justify-between"
            onClick={() => {
              if (active && manualControlsAllowed && !pending) {
                setOpenSettings("spectrometer")
              }
            }}
            onKeyDown={(e) => {
              if ((e.key === "Enter" || e.key === " ") && active && manualControlsAllowed && !pending) {
                e.preventDefault()
                setOpenSettings("spectrometer")
              }
            }}
            role="button"
            tabIndex={active && manualControlsAllowed && !pending ? 0 : -1}
            title="点击进入光谱仪设置"
          >
            <div className="flex shrink-0 items-center gap-2 min-w-0">
              <CardTitle className="text-sm font-semibold shrink-0">光谱仪</CardTitle>
              <Radio className={`size-4 transition-colors ${isSpectrumActive ? "text-primary" : "text-muted-foreground"}`} />
            </div>
            <div className="manual-device-card__header-summary">
              <span className="manual-device-card__identity truncate font-medium text-xs" title={displayedSpectrometerResource || spectrum?.detail || "未选设备"}>
                {displayedSpectrometerResource || spectrum?.detail || "未选设备"}
              </span>
              <span className="manual-device-card__state shrink-0 flex items-center gap-1.5 text-xs text-muted-foreground">
                <StatusDot state={spectrum?.detecting ? "connecting" : spectrum?.running ? "connected" : selectedSpectrometerResourceAvailable ? "ready" : "disconnected"} />
                {spectrum?.detecting ? "识别中" : spectrum?.running ? "采集中" : selectedSpectrometerResourceAvailable ? "就绪" : "未连接"}
              </span>
            </div>
            <ChevronRight className="manual-device-card__chevron size-4" />
          </CardHeader>
          <CardContent className="manual-control-content manual-device-card__content">

            <div className="manual-device-card__body">
              <dl className="manual-acquisition-metrics">
                <div><dt>积分时间</dt><dd>{formatTrimmedNumber(config.integrationTimeUs, 0)}<span>μs</span></dd></div>
                <div><dt>平均帧数</dt><dd>{config.spectrumAverageFrames}<span>帧</span></dd></div>
                <div><dt>刷新间隔</dt><dd>{config.spectrometerIntervalMs}<span>ms</span></dd></div>
                <div><dt>采集模式</dt><dd className="manual-acquisition-metrics__text">{config.autoIntegration ? "自动积分" : "手动积分"}</dd></div>
              </dl>
              <div className="manual-acquisition-status"><span>PIB 范围</span><strong>{formatTrimmedNumber(config.pibCenterWavelengthNm, 2)} ± {formatTrimmedNumber(config.pibHalfRangeNm, 2)} nm</strong></div>
            </div>

            <div className="manual-device-card__footer">
              <Button
                className={`h-9 transition-colors text-sm font-medium ${spectrum?.running ? "btn-running-pulse" : ""}`}
                disabled={!active || spectrum?.detecting || (!spectrum?.running && !selectedSpectrometerResourceAvailable)}
                onClick={() => void (spectrum?.running ? runManualCommand("spectrometer.stop") : runManualCommand("spectrometer.start", {}, true))}
                variant={spectrum?.running ? "destructive" : "default"}
              >
                {spectrum?.running ? <Square className="size-3.5 mr-1.5" /> : <Play className="size-3.5 mr-1.5" />}
                <span className="manual-device-button__label">{spectrum?.running ? "停止采集" : "开始采集"}</span>
              </Button>
            </div>
          </CardContent>
        </Card>
        <TecDeviceCard tec={snapshot?.tec} active={active && manualControlsAllowed} pending={pending} run={runManualCommand} />
      </section>
      <section className="automatic-chart-grid manual-chart-grid">
        <div className="automatic-chart-grid__power-row">
          <PowerRealtimeChart curveLineStyle={curveLineStyle} latestPointMarkerStyle={latestPointMarkerStyle} snapshot={snapshot} smoothing={config.powerSmoothing ?? true} stretch readout={
            <RealtimePowerReadout currentA={psu?.connected ? (config.powerSupplyKind === "ch341" ? psu.activeCurrentA : psu.outputCurrentA) : null} meter={meter} />
          } />
          <PowerEfficiencyChart temperature={snapshot?.tec?.testTemperatureC ?? config.testTemperatureC} keepAxesOnEmpty snapshot={snapshot} smoothing={config.powerSmoothing ?? true} stretch />
        </div>
        <SpectrumRealtimeChart snapshot={snapshot} smoothing={config.spectrumSmoothing ?? true} stretch metrics={
          <RealtimeMetricCards spectrumOnly config={config} spectrometer={spectrum}
            onOpenSpecifications={active && manualControlsAllowed && !pending ? () => setOpenSettings("spectrometer") : undefined} />
        } />
      </section>
      </fieldset>
      {openSettings && (
        <DeviceSettingsDialog
          active={active && manualControlsAllowed}
          config={config}
          kind={openSettings}
          mode="manual"
          panelEntryMode={{ checked: showPanelInputs, onChange: setPanelMode }}
          onClose={() => setOpenSettings(null)}
          onSave={handleSaveSettings}
          open={Boolean(openSettings)}
          pending={pending}
          run={runManualCommand}
          snapshot={snapshot}
          update={update}
        />
      )}
      {powerCouplingOpen && (
        <PowerCouplingView
          snapshot={snapshot}
          curveLineStyle={curveLineStyle}
          latestPointMarkerStyle={latestPointMarkerStyle}
          currentControls={<CouplingCurrentControls
            applying={applyingCurrent}
            disabled={!currentControlReady}
            maximum={maximumCurrentA}
            onApply={applyCurrent}
            onChange={setTargetCurrentA}
            pending={pending}
            value={targetCurrentA}
          />}
        />
      )}
    </div>
  )
}, (previous, next) => (
  previous.active === next.active
  && previous.curveLineStyle === next.curveLineStyle
  && previous.latestPointMarkerStyle === next.latestPointMarkerStyle
  && previous.powerCouplingOpen === next.powerCouplingOpen
  && previous.pending === next.pending
  && previous.run === next.run
  && previous.snapshot?.backend.connected === next.snapshot?.backend.connected
  && previous.snapshot?.safety.manualControlsAllowed === next.snapshot?.safety.manualControlsAllowed
  && previous.snapshot?.backend.runtimeId === next.snapshot?.backend.runtimeId
  && JSON.stringify(previous.snapshot?.manualTest) === JSON.stringify(next.snapshot?.manualTest)
  && JSON.stringify(previous.snapshot?.safety.shutdown) === JSON.stringify(next.snapshot?.safety.shutdown)
  && configurationsEqual(previous.config, next.config)
  && sameDeviceSnapshot(previous.snapshot?.devices.powerSupply, next.snapshot?.devices.powerSupply)
  && sameDeviceSnapshot(previous.snapshot?.devices.powerMeter, next.snapshot?.devices.powerMeter)
  && sameDeviceSnapshot(previous.snapshot?.devices.spectrometer, next.snapshot?.devices.spectrometer)
  && sameTecSnapshot(previous.snapshot?.tec, next.snapshot?.tec)
  && sameMeasurements(previous.snapshot?.measurements, next.snapshot?.measurements)
))
