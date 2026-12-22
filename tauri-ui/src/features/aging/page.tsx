import { useEffect, useRef, useState, type ReactNode } from "react"
import { createPortal } from "react-dom"
import { ArrowRight, ArrowUpRight, CheckCircle2, FolderOpen, OctagonAlert, ScanBarcode, ShieldCheck, SlidersHorizontal, X } from "lucide-react"
import { open } from "@tauri-apps/plugin-dialog"
import { openPath, revealItemInDir } from "@tauri-apps/plugin-opener"
import { Button } from "@/components/ui/button"
import { DialogPortal } from "@/components/dialog-portal"
import { DeviceSettingsDialog } from "@/features/devices/settings"
import { configurationPayload, type UpdateConfig } from "@/features/configuration/model"
import { sendBackendRequest, type AppConfiguration } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"
import type { CurveLineStyle } from "@/lib/appearance"
import { agingMetrics, durationClock, type AgingLane, type AgingSnapshot } from "@/lib/aging-lanes"
import { serialPowerSupply } from "@/lib/power-supply"
import { openResultFile } from "@/lib/result-file"
import "./page.css"

type Props = {
  host: HTMLElement | null
  active: boolean
  visible: boolean
  demo: boolean
  stopAll: () => Promise<unknown>
  lineStyle: CurveLineStyle
}
type Panel = "settings" | "powerSupply" | "powerMeter" | "check" | "detail"
const label = (n: number) => "工位 " + String(n).padStart(2, "0")
const message = (error: unknown) => error instanceof Error ? error.message : String(error)
const fixed = (value?: number | null) => value == null || !Number.isFinite(value) ? "—" : value.toFixed(2)

function Overlay({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  useEffect(() => {
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) close()
    }
    document.addEventListener("keydown", escape)
    return () => document.removeEventListener("keydown", escape)
  }, [close])
  return <DialogPortal><div className="dialog-overlay" onMouseDown={e => { if (e.target === e.currentTarget) close() }}>
    <section className="aging-dialog" role="dialog" aria-modal="true" aria-label={title}>
      <header><h2>{title}</h2><Button variant="ghost" size="sm" aria-label="关闭" onClick={close}><X /></Button></header>
      {children}
    </section>
  </div></DialogPortal>
}

function Trend({ snap, lineStyle }: { snap: AgingSnapshot; lineStyle: CurveLineStyle }) {
  const { completed, power, elapsed } = agingMetrics(snap)
  const points = [...snap.trend]
  if (points.length && !completed && power != null && elapsed > points[points.length - 1][0]) points.push([elapsed, power])
  if (!points.length) return <div className="aging-trend empty">{snap.automaticTest.detail || "等待首个记录点"}</div>
  const end = Math.max(1, points[points.length - 1][0])
  const values = points.map(p => p[1])
  const min = Math.min(...values), max = Math.max(...values)
  const center = (max + min) / 2, span = Math.max(0.02, (max - min) * 0.7, Math.abs(center) * 0.003)
  const path = points.map(([t, w]) => [t / end * 600, 50 - (w - center) * 50 / span])
  const last = path[path.length - 1]
  const unit = end >= 3600 ? 3600 : end >= 60 ? 60 : 1
  const suffix = unit === 3600 ? "h" : unit === 60 ? "min" : "s"
  return <div className="aging-trend" data-complete={completed}>
    <div className="aging-axis">{[center + span, center, center - span].map(y => <span key={y}>{fixed(y)}</span>)}</div>
    <div className="aging-plot">
      <svg viewBox="0 0 600 100" preserveAspectRatio="none" role="img" aria-label="光功率随老化时间变化，单位瓦">
        {[0, 50, 100].map(y => <line key={y} x1="0" x2="600" y1={y} y2={y} stroke="var(--app-border-strong)" strokeDasharray="4 4" vectorEffect="non-scaling-stroke" />)}
        <polyline fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" strokeDasharray={lineStyle === "solid" ? undefined : lineStyle === "dotted" ? "2 3" : "6 3"} vectorEffect="non-scaling-stroke" points={path.map(p => p.join(",")).join(" ")} />
      </svg>
      <span className="aging-dot" style={{ left: last[0] / 6 + "%", top: last[1] + "%" }} />
    </div>
    <div className="aging-x">{[0, 1, 2, 3, 4].map(i => <span key={i}>{Number((i * end / unit / 4).toFixed(2))} {suffix}</span>)}</div>
  </div>
}

function Metric({ title, value, unit }: { title: string; value?: number | null; unit: string }) {
  return <div><span>{title}</span><strong>{fixed(value)} <small>{unit}</small></strong></div>
}

function Station({ lane, snap, active, demo, lineStyle, panel, show, onResult, stopAll }: {
  lane: AgingLane; snap: AgingSnapshot; active: boolean; demo: boolean; lineStyle: CurveLineStyle
  panel: Panel | null; show: (p: Panel | null) => void; onResult: (result: AgingSnapshot) => void
  stopAll: Props["stopAll"]
}) {
  const { configuration, devices, automaticTest: auto, safety: { shutdown } } = snap
  const psu = devices.powerSupply, meter = devices.powerMeter
  const { completed, elapsed, remaining, power, decay, fault } = agingMetrics(snap)
  const idle = auto.state === "idle"
  const [draft, setDraft] = useState<Partial<AppConfiguration>>({})
  const config = { ...configuration, ...draft }
  const update: UpdateConfig = (key, value) => setDraft(prev => ({ ...prev, [key]: value }))
  const schedule = config.agingSchedule!
  const supply = serialPowerSupply(config.powerSupplyKind)
  const voltageReady = !supply || snap.voltageSent === config[supply.voltageKey]
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const inFlight = useRef(false)
  const disabled = !active || busy || lane.pending || !!lane.fault
  const name = label(lane.number)
  const needsStop = Boolean(psu.outputEnabled || (shutdown.requested && !shutdown.confirmed) || lane.fault)
  const issue = lane.fault || error || auto.exportError || (fault ? auto.terminalReason || shutdown.reason : "")
    || (idle && meter.state === "error" ? meter.detail : "")
  const status = lane.fault || fault ? "异常" : completed ? auto.terminalOutcome === "succeeded" ? "已完成" : "已停止"
    : idle ? needsStop ? "待下电" : "空闲" : auto.state === "ramping_down" ? "下电中" : auto.state === "paused" ? "已暂停" : "老化中"
  const badge = status === "异常" ? "bad" : status === "已完成" ? "good" : idle || completed ? "idle" : "live"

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
    inFlight.current = true
    setBusy(true)
    setError("")
    try {
      if (sync || action === "app.configure") {
        if (!config.targetCurrentA || !Number.isFinite(config.targetCurrentA) || config.targetCurrentA <= 0) throw new Error("请输入有效的老化电流")
        const saved = await request("app.configure", configurationPayload({ ...config, sn: config.sn.trim(),
          initialCurrentA: Math.min(config.initialCurrentA, config.targetCurrentA) }))
        setDraft({})
        if (action === "app.configure") return saved
      }
      const result = await request(action, args)
      if (action === "automatic.nextDevice") setDraft({})
      return result
    } catch (e) {
      setError(message(e))
      throw e
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }
  const run: RunCommand = async (...[action, args, sync]) => operate(action, args, sync).catch(() => undefined)
  const act = (action: string, args = {}, sync = false, next?: Panel | null) => {
    void operate(action, args, sync).then(() => { if (next !== undefined) show(next) }).catch(() => {})
  }
  const stop = () => {
    setError("")
    void request("stop").then(() => show(null)).catch(e => setError(message(e)))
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
  const header = <header>
    <h2>{name}</h2><span className="aging-sn" title={config.sn}>{idle ? "" : config.sn}</span>
    <span className="aging-device" data-online={!lane.fault && !!psu.connected} title={psu.detail}>电源</span>
    <span className="aging-device" data-online={!lane.fault && !!meter.ready && meter.quality === "live"} title={meter.detail}>功率计</span>
    <span className="aging-state" data-status={badge}>{badge === "good" && <CheckCircle2 />}{status}</span>
  </header>
  const warning = issue && <div className="aging-error" role="alert" title={issue}>{issue}</div>
  const stopButton = <Button size="sm" variant="outline" onClick={stop}>结束并下电</Button>
  const emergency = <Button variant="outline" size="sm" className="aging-emergency" onClick={() => void stopAll()}><OctagonAlert />全部急停</Button>
  const deviceButtons = <div className="aging-actions">
    <Button variant="outline" onClick={() => show("powerSupply")}>电源设置</Button>
    <Button variant="outline" onClick={() => show("powerMeter")}>功率计设置</Button>
  </div>
  const setup = panel === "powerSupply" || panel === "powerMeter"
  return <article className="aging-card" aria-label={name}>
    {header}
    {idle ? <>
      <div className="aging-entry">
        <label className="aging-scan"><ScanBarcode /><input value={config.sn} aria-label={name + " 产品 SN"} placeholder="扫描或输入产品 SN" disabled={busy || needsStop || !!lane.fault}
          onChange={e => update("sn", e.currentTarget.value)} /></label>
        <div className="aging-parameters">
          <label>老化电流 (A)<input type="number" step="0.01" min="0.01" disabled={busy || needsStop} value={config.targetCurrentA || ""} onChange={e => update("targetCurrentA", Number(e.currentTarget.value))} /></label>
          <label>老化时长 (h)<input type="number" min="0" step="any" disabled={busy || needsStop} value={schedule.durationMs / 3600000 || ""} onChange={e => update("agingSchedule", { ...schedule, durationUnit: "h", durationMs: Math.round(Number(e.currentTarget.value) * 3600000) })} /></label>
          <label>记录间隔 (min)<input type="number" min="0" step="any" disabled={busy || needsStop} value={schedule.intervalMs / 60000 || ""} onChange={e => update("agingSchedule", { ...schedule, intervalUnit: "min", intervalMs: Math.round(Number(e.currentTarget.value) * 60000) })} /></label>
        </div>
        {warning}
      </div>
      <footer>
        <span className="aging-safe">{lane.fault ? "状态未知" : shutdown.confirmed ? <><ShieldCheck />已确认下电</> : psu.connected ? "待确认下电" : "未连接"}</span>
        <Button size="sm" variant="ghost" onClick={() => show("settings")}>设备设置</Button>
        {needsStop && stopButton}
        {!lane.fault && !fault && <Button size="sm" onClick={() => show("check")}>启动检查<ArrowRight /></Button>}
      </footer>
    </> : <>
      <div className="aging-metrics">
        <Metric title={completed ? "末次功率" : "实时功率"} value={lane.fault ? null : power} unit="W" />
        <Metric title="衰减率" value={lane.fault ? null : decay} unit="%" />
        <Metric title="电流" value={lane.fault ? null : shutdown.confirmed ? shutdown.measuredCurrentA : psu.outputCurrentA} unit="A" />
        <Metric title="电压" value={lane.fault || shutdown.confirmed ? null : psu.outputVoltageV} unit="V" />
      </div>
      {warning || <Trend snap={snap} lineStyle={lineStyle} />}
      <footer>
        {completed ? <>
          <span className="aging-safe">{shutdown.confirmed && !lane.fault ? <><ShieldCheck />已确认下电</> : "下电未确认"}</span>
          {(auto.exportPath || demo) && <Button size="sm" variant="ghost" onClick={() => {
            if (!demo) void openResultFile(auto.exportPath!, openPath, revealItemInDir).catch(e => setError(message(e)))
          }}>查看报告<ArrowUpRight /></Button>}
          {(fault || (!demo && !auto.exportPath)) && <Button size="sm" variant="ghost" onClick={() => show("detail")}>详情</Button>}
          {!shutdown.confirmed ? stopButton : auto.canRetryExport ? <Button size="sm" onClick={() => act("automatic.retryExport")}>重试保存</Button>
            : <Button size="sm" variant="outline" disabled={disabled || !auto.canNextDevice} onClick={() => act("automatic.nextDevice")}>更换产品</Button>}
        </> : <>
          <div className="aging-time"><span>已运行 {durationClock(elapsed)}</span><span>剩余 <strong>{durationClock(remaining)}</strong></span></div>
          <Button size="sm" variant="ghost" onClick={() => show("detail")}>详情<ArrowUpRight /></Button>{stopButton}
        </>}
      </footer>
    </>}
    {setup && <DeviceSettingsDialog kind={panel} mode={panel === "powerSupply" ? "manual" : "auto"} active={active && !demo}
      config={config} update={update} snapshot={snap} pending={false} run={run} open onClose={() => show("settings")}
      onSave={async () => { await operate("app.configure") }} />}
    {setup && issue && <div className="aging-floating-error" role="alert">{issue}</div>}
    {panel && !setup && <Overlay title={name + " · " + (panel === "settings" ? "设备设置" : panel === "check" ? "启动检查" : "老化详情")} close={close}>
      <p>{config.sn || "尚未输入产品 SN"} · {config.targetCurrentA} A · {schedule.durationMs / 3600000} h · 每 {schedule.intervalMs / 60000} min 记录</p>
      <div className="aging-detail-row"><strong>{psu.label}</strong><span>{supply ? config[supply.resourceKey] : config.ch341SelectedLocationPath || "未选择端口"}</span></div>
      <div className="aging-detail-row"><strong>功率计</strong><span>{config.powerMeterResource || "未选择资源"} {config.powerMeterSerialNumber}</span></div>
      {panel === "settings" && <>
        {deviceButtons}
        <p>识别时跳过其他工位占用的串口。请核对电源端口、功率计探头与实际接线。</p>
        <div className="aging-actions">
          {psu.connected && <Button disabled={disabled} variant="outline" onClick={() => act("powerSupply.disconnect")}>安全断开电源</Button>}
          {meter.running && <Button disabled={disabled || needsStop} variant="outline" onClick={() => act("powerMeter.stop")}>停止功率采集</Button>}
        </div>
        <div className="aging-detail-row"><span>{config.outputDir}</span><Button variant="outline" onClick={changeDirectory}><FolderOpen />记录目录</Button></div>
        <div className="aging-actions">{emergency}<Button disabled={disabled} onClick={() => act("app.configure", {}, false, null)}>保存设置</Button></div>
      </>}
      {panel === "check" && <>
        <div className="aging-detail-row"><strong>升流</strong><span>{Math.min(config.initialCurrentA, config.targetCurrentA)} A 起，每步 {config.currentStepA} A</span></div>
        <div className="aging-detail-row"><strong>记录目录</strong><span>{config.outputDir}</span></div>
        <p>{psu.connected ? psu.detail : "电源未连接"} · {meter.ready ? "功率计已就绪" : meter.detail}</p>
        <div className="aging-actions">
          <Button variant="outline" disabled={disabled || needsStop} onClick={() => show("settings")}>设备设置</Button>
          {!psu.connected && <Button disabled={disabled} onClick={() => act("powerSupply.connect", {}, true)}>连接电源</Button>}
          {!meter.running && <Button disabled={disabled} onClick={() => act("powerMeter.start", {}, true)}>启动功率计</Button>}
        </div>
        {supply && psu.connected && <div className="aging-actions">
          <label>输出电压 (V)<input type="number" step="0.1" disabled={needsStop || busy} value={config[supply.voltageKey]} onChange={e => update(supply.voltageKey, Number(e.currentTarget.value))} /></label>
          <Button variant="outline" disabled={disabled || needsStop} onClick={() => act("powerSupply.setVoltage", { voltageV: config[supply.voltageKey] }, true)}>设置电压</Button>
          {!needsStop && <Button disabled={disabled || !voltageReady || !meter.ready || meter.quality !== "live" || !config.sn.trim()} onClick={() => act("powerSupply.setOutput", { enabled: true }, true)}>开启输出</Button>}
        </div>}
        <p>{!config.sn.trim() ? "请先输入产品 SN" : !meter.ready ? "请先完成设备连接并确认功率读数" : !voltageReady ? "请设置电压并确认实际电源面板" : "请确认设备、样品与电流设置，启动后将按程序加电"}</p>
        <div className="aging-actions">{emergency}{(psu.connected || needsStop) && stopButton}
          <Button disabled={disabled || !voltageReady || !config.sn.trim() || !meter.ready || meter.quality !== "live" || !psu.connected || (!!supply && !psu.outputEnabled)}
            onClick={() => act("automatic.start", {}, true, null)}>确认启动老化</Button>
        </div>
      </>}
      {panel === "detail" && <>
        <p>{auto.detail}</p>
        <p>{auto.savedPointCount ?? 0} 个记录点 · {auto.exportPath || auto.samplePath || config.outputDir}</p>
        <div className="aging-actions">{emergency}{auto.canRetryExport && <Button onClick={changeDirectory}>更换目录并保存</Button>}{!completed && stopButton}</div>
      </>}
      {warning}
    </Overlay>}
  </article>
}

export function AgingPage({ host, active, visible, demo, stopAll, lineStyle }: Props) {
  const [lanes, setLanes] = useState<AgingLane[]>([])
  const [error, setError] = useState("")
  const [panel, setPanel] = useState<{ lane: number; panel: Panel } | null>(null)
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
    async function update() {
      const before = revision.current
      try {
        const result = await sendBackendRequest(!opened && active ? "aging.open" : "aging.overview", {})
        if (cancelled) return
        if (before === revision.current) setLanes(result.lanes)
        opened = result.lanes.length === 4
        setError("")
      } catch (e) {
        if (!cancelled) setError(message(e))
      }
      if (!cancelled) timer = window.setTimeout(update, 400)
    }
    void update()
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [active, demo, visible])
  const close = () => setPanel(null)
  return <>
    {visible && host && createPortal(<>
      <h1 data-tauri-drag-region>老化测试</h1>
      <Button variant="outline" onClick={() => setPanel({ lane: 0, panel: "settings" })}><SlidersHorizontal />工位设置</Button>
      <Button className="aging-emergency" variant="outline" onClick={() => void stopAll()}><OctagonAlert />全部急停</Button>
    </>, host)}
    {visible && !panel?.lane && panel && <Overlay title="工位设置" close={close}>
      {lanes.map(({ number, snapshot: s }) => <div key={number} className="aging-detail-row">
        <strong>{label(number)}</strong><span>{s?.configuration.sn || "未上料"}</span>
        <Button variant="outline" disabled={!s} onClick={() => setPanel({ lane: number, panel: s?.automaticTest.state === "idle" ? "settings" : "detail" })}>{s?.automaticTest.state === "idle" ? "设备设置" : "查看详情"}</Button>
      </div>)}
      <Button className="aging-emergency" variant="outline" onClick={() => void stopAll()}><OctagonAlert />全部急停</Button>
    </Overlay>}
    <div className="aging-grid" hidden={!visible}>
      {error && !lanes.length && <div className="aging-error" role="alert">{error} · 实时状态不可用，请核查设备</div>}
      {!error && !lanes.length && <p>{active ? "正在准备老化工位…" : "等待后端连接"}</p>}
      {lanes.map(lane => lane.snapshot
        ? <Station key={lane.number} snap={lane.snapshot} lane={error ? { ...lane, fault: error } : lane} active={active} demo={demo} lineStyle={lineStyle} stopAll={stopAll}
          panel={visible && panel?.lane === lane.number ? panel.panel : null} show={next => setPanel(next ? { lane: lane.number, panel: next } : null)}
          onResult={result => { revision.current++; setLanes(old => old.map(l => l.number === lane.number ? { ...l, snapshot: result } : l)) }} />
        : <article key={lane.number} className="aging-card">{label(lane.number)} · {lane.fault || "正在初始化…"}</article>)}
    </div>
  </>
}
