import { memo, useEffect, useRef, useState, type ReactNode } from "react"
import { createPortal } from "react-dom"
import { ArrowUpRight, ChartLine, CheckCircle2, ClipboardCheck, ScanBarcode, Play, FolderOpen, Gauge, Info, LockKeyhole, OctagonAlert, Plug, Settings2, ShieldCheck, SlidersHorizontal, Square, X } from "lucide-react"
import { open } from "@tauri-apps/plugin-dialog"
import { openPath, revealItemInDir } from "@tauri-apps/plugin-opener"
import { Button } from "@/components/ui/button"
import { busyInteraction } from "@/components/busy-interaction"
import { CanvasLineChart } from "@/components/canvas-line-chart"
import { DialogPortal } from "@/components/dialog-portal"
import { agingPowerLines, curveLineDash, powerYAxisDomain } from "@/features/charts/realtime"
import { currentInputMaximum, DeviceSettingsDialog } from "@/features/devices/settings"
import { StatusDot } from "@/features/shared/controls"
import { sameRows } from "@/features/shared/snapshot-equality"
import { useAppearance } from "@/hooks/use-appearance"
import { configurationPayload, type UpdateConfig } from "@/features/configuration/model"
import { sendBackendRequest, type AppConfiguration } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"
import type { CurveLineStyle } from "@/lib/appearance"
import { agingInputTime, agingSummary, agingUnits, serialAgingRampHint } from "@/lib/aging"
import { agingMetrics, agingRampFields, agingTrend, agingVoltage, durationClock, type AgingLane, type AgingSnapshot } from "@/lib/aging-lanes"
import { agingLayout, agingPollDelay, readAgingSelection, saveAgingSelection, type StationState } from "@/lib/aging-layout"
import { serialPowerSupply } from "@/lib/power-supply"
import { formatPowerChange } from "@/lib/power-tooltip"
import { StationMeter, StationPower } from "./station-devices"
import { StationFields, StationRampFields, StationSettleField } from "./station-entry"
import { openResultFile } from "@/lib/result-file"
import "@fontsource-variable/noto-sans-sc"
import "@fontsource/ibm-plex-sans/latin-500.css"
import "./page.css"
import "./station-entry.css"
import "./station-monitor.css"
import "./layout-settings.css"
import "./station-settings.css"
import "./power-settings.css"

type Props = {
  host: HTMLElement | null
  active: boolean
  visible: boolean
  demo: boolean
  beginStart: () => (started: boolean) => void
  stopAll: () => Promise<unknown>
  lineStyle: CurveLineStyle
}
type Panel = "settings" | "powerSupply" | "powerMeter" | "check" | "detail" | "recovery"
const label = (n: number) => "工位 " + String(n).padStart(2, "0")
const message = (error: unknown) => error instanceof Error ? error.message : String(error)
const fixed = (value?: number | null) => value == null || !Number.isFinite(value) ? "—" : value.toFixed(2)

function Overlay({ title, close, children, footer, panel }: {
  title: string; close: () => void; children: ReactNode; footer: ReactNode; panel: Panel | "layout"
}) {
  const Icon = panel === "check" ? ClipboardCheck : panel === "detail" ? ChartLine : SlidersHorizontal
  useEffect(() => {
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) close()
    }
    document.addEventListener("keydown", escape)
    return () => document.removeEventListener("keydown", escape)
  }, [close])
  return <DialogPortal><div className="dialog-overlay motion-overlay-enter" data-aging-panel={panel} onMouseDown={e => { if (e.target === e.currentTarget) close() }}>
    <section className="device-settings-dialog aging-dialog motion-dialog-enter" role="dialog" aria-modal="true" aria-label={title}>
      <div className="device-settings-dialog__header">
        <div className="device-settings-dialog__identity">
          <div className="device-settings-dialog__icon"><Icon className="size-5" /></div>
          <h2 className="device-settings-dialog__title">{title}</h2>
        </div>
        <button type="button" className="device-settings-dialog__close" aria-label="关闭弹窗" onClick={close}><X className="size-[18px]" /></button>
      </div>
      <div className="device-settings-dialog__body">{children}</div>
      <div className="device-settings-dialog__footer">{footer}</div>
    </section>
  </div></DialogPortal>
}

const Trend = memo(function Trend({ snap, lineStyle }: { snap: AgingSnapshot; lineStyle: CurveLineStyle }) {
  const { appearance } = useAppearance()
  // Lift faint grids on small station plots while keeping the slider's 80% maximum.
  const gridOpacity = Math.sqrt(0.8 * appearance.gridOpacity)
  const { automaticTest, trend, configuration: { agingSchedule } } = snap
  const completed = automaticTest.state === "completed"
  if (!agingSchedule || !trend.length) {
    return <div className="aging-trend empty">{automaticTest.detail || "等待首个记录点"}</div>
  }
  const chart = agingTrend(agingSchedule, trend)
  const count = chart.data.length
  const color = completed ? "var(--app-success)" : agingPowerLines[0].color
  return <div className="aging-trend">
    <span className="aging-trend-title">功率趋势 (W)</span>
    <div className="aging-plot">
      <CanvasLineChart {...chart} xKey="elapsedMs" preserveAllPoints tightInsets
        appearance={{ gridOpacity }}
        ariaLabel="光功率随老化时间变化，单位瓦"
        lines={[{ ...agingPowerLines[0], color, pointStyle: "solid", pointSize: 8, pointInterval: chart.data[0]?.elapsedMs,
          interpolation: "linear", dash: curveLineDash(lineStyle) }]}
        yDomain={powerYAxisDomain(chart.data.map(point => point.powerW), { padZero: true })} />
      {!count && <span className="aging-waiting">{completed ? "本次老化未到首个记录时间" : "等待首个定时记录点"}</span>}
    </div>
  </div>
}, (previous, next) => {
  const a = previous.snap.configuration.agingSchedule, b = next.snap.configuration.agingSchedule
  return previous.lineStyle === next.lineStyle
    && previous.snap.automaticTest.state === next.snap.automaticTest.state
    && previous.snap.automaticTest.detail === next.snap.automaticTest.detail
    && a?.intervalMs === b?.intervalMs && a?.durationMs === b?.durationMs && a?.intervalUnit === b?.intervalUnit
    && sameRows(previous.snap.trend, next.snap.trend, [0, 1])
})

function Metric({ title, value, unit, format = fixed }: {
  title: string; value?: number | null; unit: string; format?: (value: number) => string
}) {
  const reading = value == null ? "—" : format(value)
  return <div><span>{title}</span><strong data-long={reading.length > 6}>{reading}<small>{unit}</small></strong></div>
}

function StationName({ number }: { number: number }) {
  return <>工位 <span className="aging-number">{String(number).padStart(2, "0")}</span></>
}

function StationBadge({ state }: { state: StationState }) {
  return <span className="aging-state" data-status={state.tone}>
    {state.tone === "good" && <CheckCircle2 />}{state.tone === "bad" && <OctagonAlert />}{state.text}
  </span>
}

type Draft = Partial<AppConfiguration>

function stationInputs(snap: AgingSnapshot, config: AppConfiguration) {
  const plan = agingSummary(config)
  const voltage = agingVoltage(snap, config)
  const maximum = currentInputMaximum(config, snap)
  const rampFields = agingRampFields(config, maximum)
  const inputError = voltage?.error || (!Number.isFinite(config.targetCurrentA) || config.targetCurrentA <= 0
    ? "请输入有效的老化电流" : maximum != null && config.targetCurrentA > maximum
    ? `老化电流不能超过 ${maximum} A` : rampFields.find(field => field.error)?.error || plan.error)
  return { plan, voltage, rampFields, inputError }
}

function displayState(state: StationState, snap: AgingSnapshot | null, draft?: Draft): StationState {
  if (!snap) return state
  if (state.tone === "live" && snap.automaticTest.state === "ramping_down") return { ...state, tone: "warning" }
  if (state.tone === "live" && (snap.feedbackAgeS ?? 0) > 10) return { ...state, text: "回读超时", tone: "bad" }
  if (state.tone === "live" && (snap.settling || snap.automaticTest.state === "setting_current"
    || snap.automaticTest.currentDwellElapsedS == null)) return { ...state, tone: "warning" }
  if (snap.automaticTest.state !== "idle" || state.tone !== "idle" || (draft && Object.keys(draft).length)) return state
  const { configuration: config, devices: { powerSupply: psu, powerMeter: meter } } = snap
  if (!config.sn.trim() || !config.outputDir.trim() || !psu.connected || psu.detecting || meter.detecting
    || !meter.running || !meter.ready || meter.quality !== "live" || !Number.isFinite(meter.powerW)) return state
  const { voltage, inputError } = stationInputs(snap, config)
  return inputError || (voltage && !voltage.ready) ? state : { ...state, text: "就绪", tone: "ready" }
}

function Station({ lane, snap, state, visible, shown, draft, setDraft, active, demo, lineStyle, panel, show, onResult, refresh, stopAll, beginStart }: {
  lane: AgingLane; snap: AgingSnapshot; active: boolean; demo: boolean; lineStyle: CurveLineStyle
  beginStart: Props["beginStart"]
  state: StationState; visible: boolean; shown: boolean; draft: Draft; setDraft: (change: (prev: Draft) => Draft) => void
  panel: Panel | null; show: (p: Panel | null) => void; onResult: (result: AgingSnapshot) => void
  refresh: () => void
  stopAll: Props["stopAll"]
}) {
  const [checkedOff, setCheckedOff] = useState(false)
  useEffect(() => { setCheckedOff(false) }, [panel, snap.backend.runtimeId])
  const [error, setError] = useState("")
  const [pendingAction, setPendingAction] = useState("")
  const busy = !!pendingAction
  const inFlight = useRef(false)
  // Preserve locks and command results while away, but release charts and observers.
  if (!visible) return null

  const { configuration, devices, automaticTest: auto, safety: { shutdown } } = snap
  const psu = devices.powerSupply, meter = devices.powerMeter
  const { completed, elapsed, remaining, power, changePercent, fault } = agingMetrics(snap)
  const idle = auto.state === "idle"
  const recovery = snap.recovery
  const locked = Boolean(recovery?.locked)
  const hasRecovery = locked || Boolean(recovery?.records.length || recovery?.report)
  const staleFeedback = !completed && !idle && ((snap.feedbackAgeS ?? 0) > 10 || !!snap.communicationFault)
  const config = { ...configuration, ...draft }
  const update: UpdateConfig = (key, value) => setDraft(prev => ({ ...prev, [key]: value }))
  const { plan, voltage, rampFields, inputError } = stationInputs(snap, config)
  const { schedule } = plan
  const supply = serialPowerSupply(config.powerSupplyKind)
  const azAddress = config.powerSupplyKind === "az" ? " · 地址 " + config.azAddress.toString(16).toUpperCase() : ""
  const voltageReady = !voltage || voltage.ready
  const disabled = !active || demo || busy || lane.pending || !!lane.fault
  const name = label(lane.number)
  const needsStop = Boolean(psu.outputEnabled || voltage?.locked || (shutdown.requested && !shutdown.confirmed) || lane.fault)
  const fields = { name, config, update, plan, disabled: !idle || busy || lane.pending || needsStop || locked }
  const issue = lane.fault || error || (locked ? "上次输出状态未知，请核查实体电源" : "") || snap.communicationFault || auto.exportError || (fault ? auto.terminalReason || shutdown.reason : "")
    || (staleFeedback ? "电源回读超时，请核查输出状态" : "")
    || (idle && meter.state === "error" ? meter.detail : "")
    || (idle && panel !== "settings" ? inputError : "")

  async function request(action: string, args: object = {}) {
    if (demo) throw new Error("演示模式不执行设备命令")
    const result = action === "stop"
      ? await sendBackendRequest("aging.stop", { lane: lane.number })
      : await sendBackendRequest("aging.command", { lane: lane.number, action, args, generation: snap.generation, runtimeId: snap.backend.runtimeId })
    onResult(result)
    return result
  }
  async function operate(action: string, args: object = {}, sync = false) {
    if (inFlight.current) throw new Error("工位指令执行中")
    if ((sync || action === "app.configure") && inputError) throw new Error(inputError)
    inFlight.current = true
    setPendingAction(action)
    setError("")
    let finishStart: ReturnType<Props["beginStart"]> | undefined
    let started = false
    try {
      if (action === "automatic.start" || action === "powerSupply.setOutput") finishStart = beginStart()
      if (sync || action === "app.configure") {
        const saved = await request("app.configure", configurationPayload({ ...config, sn: config.sn.trim() }))
        setDraft(() => ({}))
        if (action === "app.configure") return saved
      }
      const result = await request(action, args)
      started = true
      if (action === "automatic.nextDevice") setDraft(() => ({}))
      return result
    } catch (e) {
      setError(message(e))
      throw e
    } finally {
      finishStart?.(started)
      inFlight.current = false
      setPendingAction("")
      refresh()
    }
  }
  const run: RunCommand = async (...[action, args, sync]) => operate(action, args, sync).catch(() => undefined)
  const act = (action: string, args = {}, sync = false, next?: Panel | null) => {
    void operate(action, args, sync).then(() => { if (next !== undefined) show(next) }).catch(() => {})
  }
  const restart = async () => {
    if (busy || demo || !lane.restartable) return
    setPendingAction("aging.open")
    try {
      await sendBackendRequest("aging.open", { restart: lane.number, runtimeId: snap.backend.runtimeId })
      setDraft(() => ({}))
      show(null)
    } catch (e) { setError(message(e)) }
    finally { setPendingAction(""); refresh() }
  }
  const stop = () => {
    setError("")
    void request("stop").then(() => show(null)).catch(e => setError(message(e))).finally(refresh)
  }
  const close = () => show(null)
  const changeDirectory = async () => {
    if (demo) return
    try {
      const path = await open({ directory: true, multiple: false, title: "选择老化记录目录" })
      if (typeof path === "string") {
        if (completed) act("automatic.retryExport", { outputDir: path })
        else update("outputDir", path)
      }
    } catch (e) { setError(message(e)) }
  }
  const meterError = meter.state === "error" || meter.quality === "saturated" || (meter.running && meter.quality === "invalid")
  const meterLive = !meter.detecting && meter.running && meter.ready && meter.quality === "live" && Number.isFinite(meter.powerW)
  const powerUnknown = Boolean(supply && psu.connected && psu.outputEnabled == null)
  const powerAlert = locked || staleFeedback || lane.fault || psu.state === "error" || powerUnknown || (shutdown.requested && !shutdown.confirmed)
  const meterStatus = lane.fault ? "状态未知" : meterError ? "读数异常" : meter.detecting ? "识别中"
    : meterLive ? "采集中" : meter.running ? "等待读数" : "未采集"
  const powerStatus = lane.fault || locked || staleFeedback ? "输出状态未知" : shutdown.requested && !shutdown.confirmed ? "下电未确认"
    : psu.state === "error" ? "异常" : powerUnknown ? "输出状态未知" : idle && needsStop ? "待确认下电" : shutdown.confirmed ? "已确认下电"
    : psu.detecting ? "识别中" : !psu.connected ? "未连接" : psu.outputEnabled ? "输出中"
    : idle && voltage ? voltage.applied ? "已下发 " + voltage.sent + " V" : "电压待下发" : "已连接"
  const powerTone = powerAlert ? "error" : idle && needsStop ? "warning"
    : psu.connected && !shutdown.confirmed && psu.outputEnabled ? "live" : "idle"
  const powerIndicator = <span className="aging-indicator" data-tone={powerTone} title={powerStatus + " · " + psu.detail}>
    <StatusDot state={powerAlert ? "error" : psu.connected && !shutdown.confirmed ? "connected" : "idle"} />{powerStatus}
  </span>
  const meterIndicator = <span className="aging-indicator" data-tone={lane.fault || meterError ? "error" : meterLive ? "live" : "idle"} title={meterStatus + " · " + meter.detail}>
    <StatusDot state={lane.fault || meterError ? "error" : meterLive ? "connected" : "idle"} />{meterStatus}
  </span>
  const deviceStatus = <div className="aging-connections">
    <span className="aging-device"><Plug />电源{azAddress}{powerIndicator}</span>
    <span className="aging-device"><Gauge />功率计{meterIndicator}</span>
  </div>
  const warning = issue && <div className="aging-error" role="alert" title={issue}>{issue}</div>
  const stopButton = <Button className="aging-stop" size="sm" variant="outline" onClick={stop}><Square fill="currentColor" />结束并下电</Button>
  const emergency = <Button variant="outline" size="sm" className="aging-emergency" onClick={() => void stopAll()}><OctagonAlert />全部急停</Button>
  const deviceProps = { config, snap, update, run, pendingAction, disabled: !active || demo || !!lane.fault, unavailable: !!lane.fault, needsStop }
  const detecting = psu.detecting || meter.detecting
  const saveDisabled = !active || demo || !idle || !!lane.fault || !!inputError
  const saveLocked = saveDisabled || busy || lane.pending || detecting
  const canEnable = !inputError && !!psu.connected && voltageReady && meterLive && !powerAlert && !meterError
    && !locked && !!config.sn.trim() && !!config.outputDir.trim() && !fault && !lane.fault
  const canStart = canEnable && (!supply || psu.outputEnabled === true)
  const checkHint = !config.sn.trim() ? "请先输入产品 SN" : !config.outputDir.trim() ? "请选择记录目录"
    : !psu.connected ? "请先连接电源" : !meterLive ? "请启动功率计，等待有效读数"
    : !voltageReady ? config.powerSupplyKind === "az" && voltage?.value === 0 ? "格平启动电压必须大于 0 V" : "请下发本工位的输出电压"
    : supply && !psu.outputEnabled ? "请核对电源面板与样品接线，再开启输出"
    : "请核对样品与老化电流，确认后将按计划升流"
  const saveSettings = async () => {
    const saved = await run("app.configure", {})
    if (!saved) return false as const
  }
  const ready = state.tone === "ready"
  const resumeCheck = idle && canEnable && (needsStop || (!!recovery?.records.length && !Object.keys(draft).length))
  const duration = agingInputTime(schedule.durationMs, schedule.durationUnit) + " " + agingUnits[schedule.durationUnit].label
  const interval = agingInputTime(schedule.intervalMs, schedule.intervalUnit) + " " + agingUnits[schedule.intervalUnit].label
  const entryHint = needsStop ? powerStatus : detecting ? "正在识别设备" : state.tone === "bad" ? (meterError ? meterStatus : powerStatus)
    : Object.keys(draft).length ? "设置尚未保存，请在设备设置中确认"
    : config.sn.trim() ? checkHint : "请先配置设备及老化参数"
  const setup = panel === "powerSupply" || panel === "powerMeter"
  return <article className="aging-card" aria-label={name} hidden={!shown} data-idle={idle}>
    <header>
      <div className="aging-heading"><h2><StationName number={lane.number} /></h2><StationBadge state={state} /></div>
      {!idle && <div className="aging-identity">
        <div><ScanBarcode />产品 SN <span className="aging-sn" title={config.sn}>{config.sn}</span></div>
        <span>{config.targetCurrentA} A · {duration} · 每 {interval}记录</span>
      </div>}
    </header>
    {idle ? <div className="aging-entry">
      {warning}
      {(ready || resumeCheck) ? <>
        <div className="aging-product-name"><ScanBarcode /><span className="aging-sn" title={config.sn}>{config.sn}</span></div>
        <div className="aging-plan">
          <p>老化电流 {config.targetCurrentA} A · 老化时长 {duration}</p>
          <p>每 {interval}记录一次，预计 {plan.count} 个点</p>
        </div>
      </> : !warning && <p>{entryHint}</p>}
      <div className="aging-entry-actions">
        {!locked && !lane.fault && <Button className="aging-open-settings" variant="outline" onClick={() => show("settings")}><Settings2 />设备设置</Button>}
        {lane.restartable && <Button size="sm" disabled={busy || demo} onClick={restart}>重启工位</Button>}
        {hasRecovery && !lane.fault && <Button size="sm" variant="outline" onClick={() => show("recovery")}>记录恢复</Button>}
        {needsStop && !locked && !lane.restartable && stopButton}
        {(ready || resumeCheck) && <Button size="sm" disabled={busy || lane.pending || detecting}
          onClick={() => show("check")}><Play fill="currentColor" />{resumeCheck ? "继续检查" : "开始老化"}</Button>}
      </div>
    </div> : <>
      <div className="aging-monitor">
        <div className="aging-metrics">
          <Metric title={completed ? "末次功率" : "实时功率"} value={lane.fault ? null : power} unit="W" />
          <Metric title="功率变化率" value={lane.fault ? null : changePercent} unit="%" format={formatPowerChange} />
          <Metric title="电流" value={lane.fault || staleFeedback ? null : shutdown.confirmed ? shutdown.measuredCurrentA : psu.outputCurrentA} unit="A" />
          <Metric title="电压" value={lane.fault || staleFeedback || shutdown.confirmed ? null : psu.outputVoltageV} unit="V" />
        </div>
        {warning || <Trend snap={snap} lineStyle={lineStyle} />}
      </div>
      <footer>
        {lane.restartable ? <Button size="sm" disabled={busy || demo} onClick={restart}>重启工位</Button> : completed ? <>
          <span className="aging-safe">{shutdown.confirmed && !lane.fault ? <><ShieldCheck />已确认下电</> : "下电未确认"}</span>
          {(auto.exportPath || demo) && <Button size="sm" variant="ghost" onClick={() => {
            if (!demo) void openResultFile(auto.exportPath!, openPath, revealItemInDir).catch(e => setError(message(e)))
          }}>查看报告<ArrowUpRight /></Button>}
          {(fault || (!demo && !auto.exportPath)) && <Button size="sm" variant="ghost" onClick={() => show("detail")}>详情</Button>}
          {!shutdown.confirmed ? stopButton : auto.canRetryExport ? <Button size="sm" onClick={() => act("automatic.retryExport")}>重试保存</Button>
            : <Button size="sm" variant="outline" disabled={disabled || !auto.canNextDevice} onClick={() => act("automatic.nextDevice")}>更换产品</Button>}
        </> : <>
          <div className="aging-time">
            <span>已运行 {durationClock(elapsed)}</span>
            <span>剩余 {durationClock(remaining, true)}</span>
            <span>已记录 {snap.collected ?? auto.savedPointCount ?? 0} / {plan.count} 点</span>
          </div>
          <Button size="sm" variant="outline" onClick={() => show("detail")}>查看详情</Button>
          <Button className="aging-stop" size="sm" variant="outline" onClick={stop}>结束老化</Button>
        </>}
      </footer>
    </>}
    {setup && <DeviceSettingsDialog kind={panel} mode={panel === "powerSupply" ? "manual" : "auto"} active={!deviceProps.disabled}
      config={config} update={update} snapshot={snap} pending={busy || lane.pending} run={run} open onClose={() => show("settings")}
      station={{ name, emergency, warning }}
      onSave={saveSettings} />}
    {panel === "recovery" && recovery && <Overlay title={name + " · 记录恢复"} panel={panel} close={close} footer={<>
      {emergency}
      <div className="device-settings-dialog__actions">
        <Button variant="outline" disabled={disabled} onClick={() => act("recovery.refresh")}>重新检查</Button>
        <Button variant="outline" onClick={close}>关闭</Button>
        {locked && <Button disabled={disabled || !checkedOff} onClick={() => act("recovery.confirmOff", { panelOff: true })}>解除启动锁定</Button>}
      </div>
    </>}>
      <p>恢复只生成新的 Excel 报告，保留原文件。不会开启输出或继续测试。</p>
      {locked && recovery.supply && <p>上次电源 {recovery.supply}</p>}
      {locked && <label className="flex items-center gap-2"><input type="checkbox" checked={checkedOff}
        onChange={e => setCheckedOff(e.target.checked)} />我已核查本工位实体电源面板，确认输出关闭</label>}
      {recovery.records.map(record => <div key={record.id}>
        <div className="aging-detail-row flex-wrap gap-2">
          <strong className="max-w-full wrap-anywhere">{record.sn || "记录不可用"}</strong>
          {record.count != null && <span>可恢复 {record.count} / {record.planned} 条 · {record.confirmed ? "下电已确认" : "下电未确认"}</span>}
          <Button variant="outline" size="sm" disabled={disabled || record.count == null}
            onClick={() => act("recovery.export", { id: record.id })}>恢复并导出</Button>
        </div>
        {record.started && <p>开始时间 {new Date(record.started).toLocaleString()} · 最后记录 {record.last == null ? "无" : record.last + " " + record.unit}</p>}
        <p>{record.path}</p>
        {record.warning && <div role="alert" className="aging-error">{record.warning}</div>}
      </div>)}
      {!recovery.records.length && <p>没有待恢复的记录</p>}
      {recovery.report && <div><p>{recovery.report}</p>
        <Button variant="outline" onClick={() => void openResultFile(recovery.report, openPath, revealItemInDir).catch(e => setError(message(e)))}>查看恢复报告</Button></div>}
      {(error || lane.fault || locked) && warning}
    </Overlay>}
    {panel && panel !== "recovery" && !setup && <Overlay title={name + " · " + (panel === "settings" ? "设备设置" : panel === "check" ? "启动检查" : "老化详情")}
      close={close} panel={panel} footer={<>
        {emergency}
        {panel === "settings" && inputError && <span className="aging-error" role="alert">{inputError}</span>}
        <div className="device-settings-dialog__actions">
          {panel === "settings" && <>
            {needsStop && stopButton}
            <Button variant="outline" onClick={close}>关闭</Button>
            <Button className="device-settings-dialog__save" disabled={saveDisabled} aria-disabled={saveLocked}
              onClick={() => { if (!saveLocked) act("app.configure", {}, false, null) }}>保存设置</Button>
          </>}
          {panel === "check" && <>
            {(psu.connected || needsStop) && stopButton}
            {supply && !needsStop && <Button variant="outline" disabled={disabled || detecting || !canEnable}
              onClick={() => act("powerSupply.setOutput", { enabled: true }, true)}>开启输出</Button>}
            <Button disabled={disabled || detecting || !canStart} onClick={() => act("automatic.start", {}, true, null)}>确认启动老化</Button>
          </>}
          {panel === "detail" && <>
            {auto.canRetryExport && <Button onClick={changeDirectory}>更换目录并保存</Button>}
            {!completed && stopButton}
          </>}
        </div>
      </>}>
      {panel === "settings" ? <div className="aging-summary" role="group" aria-label="老化参数"
        {...busyInteraction(() => inFlight.current || !!detecting || fields.disabled)}>
        <StationFields {...fields} />
        <StationRampFields fields={rampFields} update={update} disabled={fields.disabled} />
        <StationSettleField {...fields} />
        <span className="aging-ramp-hint">
          {supply
            ? `${serialAgingRampHint}，最后一步按剩余电流调整。`
            : "CH341 按本工位设置降流，降流间隔不得小于 1.1 s。"}
        </span>
      </div> : <dl className="aging-summary">
        <div><dt>产品 SN</dt><dd>{config.sn || "未输入"}</dd></div>
        <div><dt>老化电流</dt><dd>{config.targetCurrentA} A</dd></div>
        <div><dt>老化时长</dt><dd>{agingInputTime(schedule.durationMs, schedule.durationUnit)} {agingUnits[schedule.durationUnit].label}</dd></div>
        <div><dt>记录间隔</dt><dd>{agingInputTime(schedule.intervalMs, schedule.intervalUnit)} {agingUnits[schedule.intervalUnit].label}</dd></div>
      </dl>}
      {panel === "detail" ? <>
        {deviceStatus}
        <div className="aging-detail-row"><strong>{psu.label}{azAddress}</strong><span>{supply ? config[supply.resourceKey] : config.ch341SelectedLocationPath}</span></div>
        <div className="aging-detail-row"><strong>功率计</strong><span>{config.powerMeterResource} {config.powerMeterSerialNumber}</span></div>
        <p>{auto.detail}</p>
        <div className="aging-detail-row"><strong>记录进度</strong><span>采集 {snap.collected ?? auto.savedPointCount ?? 0} 条 · 写入硬盘 {auto.savedPointCount ?? 0} 条</span></div>
        {!completed && <div className="aging-detail-row"><strong>电源回读</strong><span>{snap.feedbackAgeS == null ? "等待回读" : Math.floor(snap.feedbackAgeS) + " 秒前"}</span></div>}
        <p>{auto.exportPath || auto.samplePath || config.outputDir}</p>
      </> : <>
        <div className="aging-devices" {...busyInteraction(() => inFlight.current || busy || lane.pending || !!detecting || !!lane.fault || (!active && !demo))}>
          <StationPower {...deviceProps} check={panel === "check"} configure={panel === "settings" ? () => show("powerSupply") : undefined} />
          <StationMeter {...deviceProps} configure={panel === "settings" ? () => show("powerMeter") : undefined} />
          <div className="aging-directory">
            <FolderOpen /><strong>记录目录</strong>
            <span title={config.outputDir}>{config.outputDir || "未选择目录"}</span>
            {panel === "settings" && <Button variant="outline" onClick={changeDirectory}>更改目录</Button>}
          </div>
        </div>
        {panel === "check" && <>
          <div className="aging-detail-row">
            <span>{supply
              ? serialAgingRampHint
              : `从 ${config.initialCurrentA} A 起，每步增加 ${config.currentStepA} A`}</span>
            <Button variant="outline" disabled={disabled || needsStop || detecting} onClick={() => show("settings")}>设备设置</Button>
          </div>
          {!issue && <p role="status" className="aging-check-hint">{checkHint}</p>}
        </>}
      </>}
      {warning}
    </Overlay>}
  </article>
}

function LayoutSettings({ layout, drafts, selected, close, apply, openStation, stopAll }: {
  layout: ReturnType<typeof agingLayout>; drafts: Record<number, Draft>; selected: number[]
  close: () => void; apply: (numbers: number[]) => void; openStation: (lane: number, panel: Panel) => void
  stopAll: Props["stopAll"]
}) {
  const [choice, setChoice] = useState(() => layout.some(({ lane }) => selected.includes(lane.number))
    ? selected : layout.map(({ lane }) => lane.number))
  const checked = layout.filter(({ lane, state }) => state.locked || choice.includes(lane.number))
  return <Overlay title="工位设置" panel="layout" close={close} footer={<>
    <Button className="aging-emergency" variant="outline" onClick={() => void stopAll()}><OctagonAlert />全部急停</Button>
    <div className="device-settings-dialog__actions">
      <Button variant="outline" onClick={close}>取消</Button>
      <Button disabled={!checked.length} onClick={() => apply(choice.length ? choice : checked.map(({ lane }) => lane.number))}>应用布局</Button>
    </div>
  </>}>
    <div className="aging-layout-list">
      <div className="aging-layout-head">
        <span>显示工位</span><span>产品 SN</span><span>状态</span><span>操作</span>
      </div>
      {layout.map(({ lane: { number, snapshot: s }, state }) => {
        const sn = drafts[number]?.sn ?? s?.configuration.sn
        return <div className="aging-layout-row" key={number}>
          <label>
            <strong>
              <input type="checkbox" aria-label={"显示" + label(number)} checked={state.locked || choice.includes(number)}
                disabled={state.locked} onChange={e => setChoice(e.currentTarget.checked
                  ? [...choice, number] : choice.filter(n => n !== number))} />
              <span><StationName number={number} /></span>
              {state.locked && <LockKeyhole aria-label="保持显示" />}
            </strong>
            <span className="aging-sn" title={sn}>{sn || "未上料"}</span>
            <StationBadge state={state} />
          </label>
          <Button variant="ghost" disabled={!s} onClick={() => openStation(number, s?.automaticTest.state === "idle" ? "settings" : "detail")}>
            {s?.automaticTest.state === "idle" ? <><Settings2 />设备设置</> : <><ArrowUpRight />查看详情</>}
          </Button>
        </div>
      })}
    </div>
    <aside className="aging-layout-preview">
      <div className="aging-layout-info">
        <strong>布局预览</strong>
        <span role="status">{checked.length
          ? <>已选 <b>{checked.length}</b> / {layout.length} 个工位</>
          : "请至少选择 1 个工位"}</span>
      </div>
      <div className="aging-preview-grid" data-count={checked.length} aria-label="工位排列">
        {checked.map(({ lane }) => <div key={lane.number} aria-label={label(lane.number)}>
          <strong>{String(lane.number).padStart(2, "0")}</strong>
          <span aria-hidden="true" /><span aria-hidden="true" />
        </div>)}
      </div>
      <p><Info />布局仅影响本机显示。运行中、异常或下电未确认的工位始终显示。</p>
    </aside>
  </Overlay>
}

export function AgingPage({ host, active, visible, demo, stopAll: stopAllStations, lineStyle, beginStart }: Props) {
  const [lanes, setLanes] = useState<AgingLane[]>([])
  const [selected, setSelected] = useState(readAgingSelection)
  const [drafts, setDrafts] = useState<Record<number, Draft>>({})
  const [error, setError] = useState("")
  const [panel, setPanel] = useState<{ lane: number; panel: Panel } | null>(null)
  const refreshRef = useRef<(() => void) | null>(null)
  const refresh = () => refreshRef.current?.()
  const stopAll = () => stopAllStations().finally(refresh)
  const revision = useRef(0)
  useEffect(() => {
    if (!visible) { setPanel(null); return }
    if (demo) {
      if (!lanes.length) void import("./demo").then(({ previewLanes }) => setLanes(previewLanes()))
      return
    }
    let cancelled = false
    let timer: number
    let opened = false
    let reading = false
    let refreshPending = false
    refreshRef.current = () => {
      window.clearTimeout(timer)
      if (reading) refreshPending = true
      else void update()
    }
    async function update() {
      reading = true
      let delay = 400
      const before = revision.current
      const requestedAt = performance.now()
      try {
        const result = await sendBackendRequest(!opened && active ? "aging.open" : "aging.overview", {})
        if (cancelled || refreshPending || before !== revision.current) return
        // Never promote a delayed pre-freeze overview to live instrument feedback.
        if (performance.now() - requestedAt > 2000) {
          setError("状态更新延迟，正在重新读取")
          delay = 0
          return
        }
        delay = agingPollDelay(result.lanes)
        setLanes(result.lanes)
        opened = result.lanes.length === 4
        setError("")
      } catch (e) {
        if (!cancelled && !refreshPending && before === revision.current) setError(message(e))
      } finally {
        reading = false
        if (!cancelled) timer = window.setTimeout(update, refreshPending ? 0 : delay)
        refreshPending = false
      }
    }
    void update()
    return () => { cancelled = true; refreshRef.current = null; window.clearTimeout(timer) }
  }, [active, demo, visible])
  const close = () => setPanel(null)
  const layout = agingLayout(error ? lanes.map(lane => ({ ...lane, fault: error })) : lanes, selected)
    .map(item => ({ ...item, state: displayState(item.state, item.lane.snapshot, drafts[item.lane.number]) }))
  const count = layout.filter(item => item.shown).length
  return <>
    {visible && host && createPortal(<>
      <h1 className="sr-only">老化测试</h1>
      {count > 0 && <span className="aging-count" data-tauri-drag-region>显示 {count} / {lanes.length} 个工位</span>}
      <Button variant="outline" disabled={!lanes.length} onClick={() => setPanel({ lane: 0, panel: "settings" })}><SlidersHorizontal />工位设置</Button>
      <Button className="aging-emergency" variant="outline" onClick={() => void stopAll()}><OctagonAlert />全部急停</Button>
    </>, host)}
    {visible && panel?.lane === 0 && <LayoutSettings layout={layout} drafts={drafts} selected={selected}
      close={close} stopAll={stopAll} openStation={(lane, panel) => setPanel({ lane, panel })}
      apply={numbers => { setSelected(numbers); saveAgingSelection(numbers); close() }} />}
    <div className="aging-grid" data-count={count} hidden={!visible}>
      {error && !lanes.length && <div className="aging-error" role="alert">{error} · 实时状态不可用，请核查设备</div>}
      {!error && !lanes.length && <p>{active ? "正在准备老化工位…" : "等待后端连接"}</p>}
      {layout.map(({ lane, state, shown }) => lane.snapshot
        ? <Station key={lane.number} snap={lane.snapshot} lane={lane} state={state} visible={visible} shown={shown}
          draft={drafts[lane.number] ?? {}} setDraft={change => setDrafts(old => ({ ...old, [lane.number]: change(old[lane.number] ?? {}) }))}
          active={active} demo={demo} lineStyle={lineStyle} stopAll={stopAll} beginStart={beginStart}
          panel={visible && panel?.lane === lane.number ? panel.panel : null} show={next => setPanel(next ? { lane: lane.number, panel: next } : null)}
          refresh={refresh}
          onResult={result => { revision.current++; setLanes(old => old.map(l => l.number === lane.number && l.snapshot?.backend.runtimeId === result.backend.runtimeId ? { ...l, snapshot: result } : l)) }} />
        : <article key={lane.number} className="aging-card" aria-label={label(lane.number)} hidden={!shown}>
          <header><h2><StationName number={lane.number} /></h2><StationBadge state={state} /></header>
          {lane.fault && <div className="aging-error" role="alert">{lane.fault}</div>}
        </article>)}
    </div>
  </>
}
