import { CircleAlert, CircleCheck, Info } from "lucide-react"
import { useRef, useState, type FormEvent } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import type { BackendSnapshot } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"

type Capture = NonNullable<BackendSnapshot["manualTest"]>["capture"]

function PanelReadingField({ id, label, unit, value, onChange, required = false }: {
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
          id={id} inputMode="decimal" type="number" min="0" step="any" required={required}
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
  const lock = useRef(false)
  const panelCapture = capture?.source === "panel" ? capture : undefined
  const ready = enabled && meterRunning && hasSn &&
    Number.isFinite(Number(current)) && Number(current) > 0 &&
    (voltage === "" || (Number.isFinite(Number(voltage)) && Number(voltage) > 0))

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (lock.current || !ready) return
    lock.current = true
    setError("")
    try {
      const result = await run("manual.capturePanelPoint", {
        currentA: Number(current), voltageV: voltage === "" ? null : Number(voltage),
      }, true)
      const saved = result?.manualTest?.capture
      if (saved?.source === "panel" && saved.state === "recorded") {
        setCurrent("")
        setVoltage("")
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      lock.current = false
    }
  }

  const status = !hasSn ? "请填写产品 SN" : !meterRunning ? "请启动功率计采集" : ""
  const captureState = !status && panelCapture?.detail ? panelCapture.state : undefined
  const tone = error || captureState === "failed" ? "error" : captureState === "recorded" ? "success" : "info"
  const StatusIcon = tone === "error" ? CircleAlert : tone === "success" ? CircleCheck : Info

  return (
    <form className="manual-panel-point flex min-w-0 flex-1 flex-col gap-3" onSubmit={submit}>
      <fieldset aria-label="面板读数" className="grid min-w-0 grid-cols-2 items-end gap-3" disabled={!enabled}>
        <PanelReadingField id="manual-panel-current" label="实测电流" unit="A" required value={current} onChange={setCurrent} />
        <PanelReadingField id="manual-panel-voltage" label="实测电压" unit="V" value={voltage} onChange={setVoltage} />
      </fieldset>
      <div className="mt-auto grid gap-2 border-t pt-2">
        <div role="status" data-tone={tone} className="manual-panel-point__status flex items-start gap-2 text-sm leading-5 text-muted-foreground">
          <StatusIcon aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
          <span className="min-w-0 wrap-anywhere">{error || status || panelCapture?.detail || "确认功率稳定后记录，结束后手动下电"}</span>
        </div>
        <Button size="lg" disabled={!ready} type="submit">记录此电流点</Button>
      </div>
    </form>
  )
}
