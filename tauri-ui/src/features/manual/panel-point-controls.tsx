import { CircleAlert, CircleCheck, Info } from "lucide-react"
import { useLayoutEffect, useRef, useState, type FormEvent, type KeyboardEvent, type Ref } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import type { BackendSnapshot } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"

type Capture = NonNullable<BackendSnapshot["manualTest"]>["capture"]

function PanelReadingField({ id, label, unit, value, onChange, inputRef, required = false }: {
  inputRef: Ref<HTMLInputElement>
  id: string
  label: string
  unit: string
  value: string
  onChange: (value: string) => void
  required?: boolean
}) {
  return (
    <div className="grid min-w-0 gap-1">
      <Label className="flex-wrap gap-x-1.5 gap-y-0 text-sm font-medium leading-5" htmlFor={id}>
        <span>{label}<span className="sr-only"> ({unit})</span></span>
        {!required && <span className="text-xs font-normal text-muted-foreground">选填</span>}
      </Label>
      <div className="relative">
        <Input className="h-9 pr-8 text-right text-lg font-medium tabular-nums md:text-lg"
          ref={inputRef} id={id} inputMode="decimal" enterKeyHint={required ? "next" : "done"} type="number" min="0" step="any" required={required}
          placeholder="—" value={value} onChange={event => onChange(event.target.value)} />
        <span aria-hidden="true" className="pointer-events-none absolute inset-y-0 right-3 flex items-center text-sm text-muted-foreground">{unit}</span>
      </div>
    </div>
  )
}

export function PanelPointControls({ capture, enabled, meterRunning, hasSn, run }: {
  capture: Capture
  enabled: boolean
  meterRunning: boolean
  hasSn: boolean
  run: RunCommand
}) {
  const [current, setCurrent] = useState("")
  const [voltage, setVoltage] = useState("")
  const [error, setError] = useState("")
  const [submitting, setSubmitting] = useState(false)
  const currentInput = useRef<HTMLInputElement>(null)
  const voltageInput = useRef<HTMLInputElement>(null)
  const restoreFocus = useRef<HTMLInputElement | null>(null)
  const lock = useRef(false)
  const panelCapture = capture?.source === "panel" ? capture : undefined
  const validCurrent = Number.isFinite(Number(current)) && Number(current) > 0
  const ready = enabled && !submitting && meterRunning && hasSn && validCurrent &&
    (voltage === "" || (Number.isFinite(Number(voltage)) && Number(voltage) > 0))

  // The parent disables the fields while the command is pending.
  useLayoutEffect(() => {
    if (!enabled || submitting || !restoreFocus.current) return
    const target = restoreFocus.current
    restoreFocus.current = null
    if (document.activeElement === document.body || target.form?.contains(document.activeElement)) {
      target.focus()
    }
  }, [enabled, submitting])

  function handleKeyDown(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key !== "Enter" || event.nativeEvent.isComposing || !(event.target instanceof HTMLInputElement)) return
    event.preventDefault()
    if (event.repeat || lock.current || !enabled) return
    if (!validCurrent) {
      currentInput.current?.focus()
      return
    }
    if (event.target === currentInput.current && !event.ctrlKey) {
      voltageInput.current?.focus()
      return
    }
    if (ready) event.currentTarget.requestSubmit()
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (lock.current || !ready) return
    lock.current = true
    restoreFocus.current = document.activeElement === voltageInput.current ? voltageInput.current : currentInput.current
    setSubmitting(true)
    setError("")
    try {
      const result = await run("manual.capturePanelPoint", {
        currentA: Number(current), voltageV: voltage === "" ? null : Number(voltage),
      }, true)
      const saved = result?.manualTest?.capture
      if (saved?.source === "panel" && saved.state === "recorded") {
        setCurrent("")
        setVoltage("")
        restoreFocus.current = currentInput.current
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      lock.current = false
      setSubmitting(false)
    }
  }

  const status = !hasSn ? "请填写产品 SN" : !meterRunning ? "请启动功率计采集" : ""
  const captureState = !status && panelCapture?.detail ? panelCapture.state : undefined
  const tone = error || captureState === "failed" ? "error" : captureState === "recorded" ? "success" : "info"
  const StatusIcon = tone === "error" ? CircleAlert : tone === "success" ? CircleCheck : Info

  return (
    <form className="manual-panel-point flex min-w-0 flex-1 flex-col gap-1" onSubmit={submit} onKeyDown={handleKeyDown}>
      <fieldset aria-label="面板读数" className="grid min-w-0 grid-cols-2 items-end gap-3" disabled={!enabled || submitting}>
        <PanelReadingField inputRef={currentInput} id="manual-panel-current" label="实测电流" unit="A" required value={current} onChange={setCurrent} />
        <PanelReadingField inputRef={voltageInput} id="manual-panel-voltage" label="实测电压" unit="V" value={voltage} onChange={setVoltage} />
      </fieldset>
      <p className="text-xs text-muted-foreground">回车切到电压，再按回车记录</p>
      <div className="mt-auto grid gap-2 border-t pt-2">
        <div role="status" data-tone={tone} className="manual-panel-point__status flex items-start gap-2 text-sm leading-5 text-muted-foreground">
          <StatusIcon aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
          <span className="min-w-0 wrap-anywhere">{error || status || panelCapture?.detail || "确认功率稳定后记录，结束后手动下电"}</span>
        </div>
        <Button size="lg" disabled={!ready} type="submit">记录此电流点 <span className="text-xs font-normal">Ctrl+Enter</span></Button>
      </div>
    </form>
  )
}
