import { DialogPortal } from "@/components/dialog-portal"
import { Field } from "@/components/field"
import { NativeSelect } from "@/components/native-select"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { formatFixedNumber, StatusDot } from "@/features/shared/controls"
import type { TecChannelSnapshot, TecSnapshot } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"
import { ChevronRight, Thermometer, X } from "lucide-react"
import { useEffect, useRef, useState } from "react"

const channels = [1, 2] as const
const temperatureRows = [
  ["实测", "measuredC"],
  ["设定", "targetC"],
] as const

export function tecAlarmText(alarm: number | undefined) {
  if (alarm == null) return "状态未确认"
  if (alarm === 0) return "正常"
  if (alarm === 1) return "高温报警"
  if (alarm === 2) return "低温报警"
  return `未知报警 ${alarm}`
}

function TecChannelControl({ channel, reading, connected, disabled, pending, run }: {
  channel: 1 | 2
  reading: TecChannelSnapshot | undefined
  connected: boolean
  disabled: boolean
  pending: boolean
  run: RunCommand
}) {
  const [draft, setDraft] = useState("")
  const targetId = `tec-target-${channel}`
  const alarm = reading?.alarm
  const canTurnOn = reading?.enabled === false && alarm === 0
  return (
    <section aria-label={`通道 ${channel}`} className="min-w-0 space-y-3 rounded-lg border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">通道 {channel}</h3>
        <span className={alarm ? "text-xs text-[var(--app-danger)]" : "text-xs text-muted-foreground"}>{tecAlarmText(alarm)}</span>
      </div>
      <dl className="grid grid-cols-2 gap-2 text-xs">
        <div>
          <dt className="text-muted-foreground">实测温度</dt>
          <dd className="mt-1 text-base font-medium tabular-nums">{formatFixedNumber(reading?.measuredC, 2)} °C</dd>
        </div>
        <div>
          <dt className="text-muted-foreground">当前设定</dt>
          <dd className="mt-1 text-base font-medium tabular-nums">{formatFixedNumber(reading?.targetC, 2)} °C</dd>
        </div>
      </dl>
      <form className="space-y-1.5" onSubmit={(event) => {
        event.preventDefault()
        if (disabled || pending || !reading || draft === "") return
        void run("tec.setTemperature", { channel, targetC: Number(draft) }).then((result) => {
          if (result) setDraft((value) => value === draft ? "" : value)
        })
      }}>
        <Label htmlFor={targetId}>新设定（°C）</Label>
        <div className="flex gap-2">
          <Input className="h-8 min-w-0 tabular-nums" disabled={disabled || !reading} id={targetId} min={-40} max={100} step={0.01} type="number" onChange={(event) => setDraft(event.target.value)} value={draft} />
          <Button aria-disabled={pending} disabled={disabled || !reading || draft === ""} size="sm" type="submit" variant="outline">设定</Button>
        </div>
      </form>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs text-muted-foreground">{reading ? (reading.enabled ? "控温已开启" : "控温已关闭") : "控温状态未知"}</span>
        <Button
          aria-disabled={pending}
          className="min-w-20"
          disabled={disabled || !connected || (reading?.enabled === false && !canTurnOn)}
          onClick={() => void run("tec.setEnabled", { channel, enabled: canTurnOn })}
          size="sm"
          variant="outline"
        >
          {canTurnOn ? "开启控温" : "关闭控温"}
        </Button>
      </div>
    </section>
  )
}

export function TecSettingsDialog({ tec, active, pending, run, onClose }: {
  tec?: TecSnapshot
  active: boolean
  pending: boolean
  run: RunCommand
  onClose: () => void
}) {
  const [selectedResource, selectResource] = useState<string | null>(null)
  const [commandError, setCommandError] = useState("")
  const commandLock = useRef(false)
  const [running, setRunning] = useState(false)
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  const connected = tec?.connected === true
  const disabled = !active || !tec
  const resources = tec?.resources
  const resource = connected ? tec.resource : selectedResource ?? tec?.resource ?? ""
  const resourceAvailable = resources?.includes(resource) === true
  const canDisconnect = tec?.channels.length === channels.length && tec.channels.every((channel) => !channel.enabled)
  const connectionHint = !tec
    ? "当前后端未启用 TEC 温控"
    : connected
      ? "请先关闭两个通道的控温，再断开串口"
      : resources?.length === 0 ? "未找到串口，请检查连接后重新识别" : "请选择温控仪对应的串口"

  useEffect(() => {
    const body = document.body
    const previousOverflow = body.style.overflow
    const previousPadding = body.style.paddingRight
    const scrollbarWidth = window.innerWidth - document.documentElement.clientWidth
    body.style.overflow = "hidden"
    if (scrollbarWidth > 0 && !getComputedStyle(document.documentElement).scrollbarGutter.includes("stable")) {
      body.style.paddingRight = `${scrollbarWidth}px`
    }
    closeButtonRef.current?.focus()
    return () => {
      body.style.overflow = previousOverflow
      body.style.paddingRight = previousPadding
    }
  }, [])

  const execute: RunCommand = async (...args) => {
    if (disabled || pending || commandLock.current) return
    commandLock.current = true
    setRunning(true)
    setCommandError("")
    try {
      return await run(...args)
    } catch (reason) {
      setCommandError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      commandLock.current = false
      setRunning(false)
    }
  }

  return (
    <DialogPortal>
      <div className="dialog-overlay motion-overlay-enter" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose() }}>
        <div aria-labelledby="tec-dialog-title" aria-modal="true" className="device-settings-dialog motion-dialog-enter" onKeyDown={(event) => {
          if (event.key === "Escape" && !event.defaultPrevented) onClose()
        }} role="dialog">
          <div className="device-settings-dialog__header">
            <div className="device-settings-dialog__identity">
              <div className="device-settings-dialog__icon"><Thermometer className="size-5" /></div>
              <div>
                <h2 className="device-settings-dialog__title" id="tec-dialog-title">TEC 温控</h2>
                <p className="device-settings-dialog__description">TLTP-TEC1210-2 · RS-232</p>
              </div>
            </div>
            <button aria-label="关闭 TEC 设置" className="device-settings-dialog__close" onClick={onClose} ref={closeButtonRef} type="button"><X className="size-[18px]" /></button>
          </div>
          <div aria-busy={running} className="device-settings-dialog__body space-y-3">
            <div className="flex flex-wrap items-end gap-2">
              <Field className="min-w-44 flex-1" label="温控仪串口">
                <NativeSelect disabled={disabled || connected || !resources?.length} onChange={selectResource} value={connected || resourceAvailable ? resource : ""}>
                  <option disabled value="">选择串口</option>
                  {resources?.map((item) => <option key={item} value={item}>{item}</option>)}
                </NativeSelect>
              </Field>
              <Button aria-disabled={pending || running} disabled={disabled || connected} onClick={() => void execute("tec.refresh")} size="sm" variant="outline">识别</Button>
              <Button
                aria-disabled={pending || running}
                className="min-w-16"
                disabled={disabled || (connected ? !canDisconnect : !resourceAvailable)}
                onClick={() => { void (connected ? execute("tec.disconnect") : execute("tec.connect", { resource })) }}
                size="sm"
              >{connected ? "断开" : "连接"}</Button>
            </div>
            <div className="min-h-5 text-xs text-muted-foreground" role="status">
              {running ? "正在执行 TEC 操作…" : connectionHint}
            </div>
            {(commandError || tec?.error) && <p className="break-words text-sm text-[var(--app-danger)]" role="alert">{commandError || tec?.error}</p>}
            <div className="grid gap-3 sm:grid-cols-2">
              {channels.map((channel) => <TecChannelControl
                channel={channel}
                connected={connected}
                disabled={disabled}
                key={channel}
                pending={pending || running}
                reading={tec?.channels.find((item) => item.channel === channel)}
                run={execute}
              />)}
            </div>
          </div>
          <div className="device-settings-dialog__footer">
            <p className="device-settings-dialog__hint">{connected ? "关闭此窗口后，温控仪继续运行" : ""}</p>
            <div className="device-settings-dialog__actions">
              <Button className="device-settings-dialog__cancel" onClick={onClose} variant="outline">关闭</Button>
            </div>
          </div>
        </div>
      </div>
    </DialogPortal>
  )
}

export function TecDeviceCard({ tec, active, pending, run }: {
  tec?: TecSnapshot
  active: boolean
  pending: boolean
  run: RunCommand
}) {
  const [open, setOpen] = useState(false)
  const alarm = tec?.channels.some((channel) => channel.alarm !== 0) === true
  const status = tec?.error ? "通信异常" : alarm ? "温控报警" : tec?.connected ? "已连接" : "未连接"
  const available = active && !pending
  const resource = tec?.resource || "未选串口"
  const controlStatus = tec?.channels.map(({ channel, enabled }) => `${channel} 路${enabled ? "开" : "关"}`).join(" · ") || "--"
  return (
    <>
      <Card className="manual-device-card manual-device-card--acquisition manual-device-card--tec shadow-none" size="sm">
        <CardHeader
          aria-label="TEC 温控"
          aria-disabled={!available}
          className="manual-device-card__header flex flex-row items-center justify-between"
          data-unavailable={!active}
          onClick={() => { if (available) setOpen(true) }}
          onKeyDown={(event) => {
            if (available && (event.key === "Enter" || event.key === " ")) {
              event.preventDefault()
              setOpen(true)
            }
          }}
          role="button"
          tabIndex={available ? 0 : -1}
          title="点击进入 TEC 温控设置"
        >
          <div className="flex shrink-0 items-center gap-2 min-w-0">
            <CardTitle className="text-sm font-semibold shrink-0">TEC 温控</CardTitle>
            <Thermometer className={`size-4 transition-colors ${tec?.connected ? "text-primary" : "text-muted-foreground"}`} />
          </div>
          <div className="manual-device-card__header-summary">
            <span className="manual-device-card__identity truncate font-medium text-xs" title={resource}>{resource}</span>
            <span className="manual-device-card__state shrink-0 flex items-center gap-1.5 text-xs text-muted-foreground">
              <StatusDot state={tec?.error || alarm ? "error" : tec?.connected ? "connected" : undefined} />{status}
            </span>
          </div>
          <ChevronRight className="manual-device-card__chevron size-4" />
        </CardHeader>
        <CardContent className="manual-control-content manual-device-card__content">
          <div className="manual-device-card__body">
            <dl className="manual-acquisition-metrics">
              {temperatureRows.flatMap(([label, field]) => channels.map((channel) => {
                const reading = tec?.channels.find((item) => item.channel === channel)
                return (
                  <div key={`${field}-${channel}`}>
                    <dt>通道 {channel} {label}</dt>
                    <dd>{formatFixedNumber(reading?.[field], 2)}<span>°C</span></dd>
                  </div>
                )
              }))}
            </dl>
            <div className="manual-acquisition-status"><span>控温状态</span><strong>{controlStatus}</strong></div>
          </div>
          <div className="manual-device-card__footer">
            <Button className="h-9 transition-colors text-sm font-medium" disabled={!active} aria-disabled={pending} onClick={() => { if (available) setOpen(true) }} variant="outline">
              <span className="manual-device-button__label">温控设置</span>
            </Button>
          </div>
        </CardContent>
      </Card>
      {open && <TecSettingsDialog active={active} onClose={() => setOpen(false)} pending={pending} run={run} tec={tec} />}
    </>
  )
}
