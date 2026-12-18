import { DialogPortal } from "@/components/dialog-portal"
import { NumericReadout } from "@/components/numeric-readout"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { PowerRealtimeChart } from "@/features/charts/realtime"
import { NumberInput } from "@/features/shared/controls"
import type { BackendSnapshot } from "@/lib/backend"
import type { CurveLineStyle, LatestPointMarkerStyle } from "@/lib/appearance"
import { useState, type CSSProperties, type ReactNode } from "react"
import "./power-coupling-view.css"

export function couplingPowerText(snapshot: BackendSnapshot | null): string {
  const meter = snapshot?.devices.powerMeter
  return snapshot?.backend.connected && meter?.running && meter.quality === "live"
    && typeof meter.powerW === "number" && Number.isFinite(meter.powerW)
    ? meter.powerW.toFixed(3) : "--"
}

export function CouplingCurrentControls({ value, maximum, disabled, pending, applying, onChange, onApply }: {
  value: number
  maximum?: number
  disabled: boolean
  pending: boolean
  applying: boolean
  onChange: (value: number) => void
  onApply: (value?: number) => Promise<string | undefined>
}) {
  const [error, setError] = useState<string>()
  const blocked = disabled || pending || applying
  const apply = async (value?: number) => {
    if (blocked) return
    setError(undefined)
    setError(await onApply(value))
  }
  return (
    <div className="power-coupling__current" role="group" aria-label="电流设置">
      <Label className="power-coupling__current-label" htmlFor="coupling-current">设定电流</Label>
      <div className="power-coupling__current-input">
        <NumberInput
          aria-label="设定电流 (A)"
          className="h-9 pr-7"
          disabled={disabled}
          horizontalStep="0.1"
          id="coupling-current"
          max={maximum}
          min={0}
          onChange={(value) => { setError(undefined); onChange(value) }}
          onConfirm={(value) => void apply(value)}
          step="1"
          trailingUnit="A"
          value={value}
        />
      </div>
      <Button
        aria-busy={applying}
        aria-disabled={blocked}
        disabled={disabled}
        onClick={() => void apply()}
        size="lg"
        title="设置电流（在输入框内按 Ctrl+Enter）"
        type="button"
        variant="outline"
      >{applying ? "设置中…" : "设置电流"}</Button>
      {error && <p className="power-coupling__current-error" role="alert">电流未设置：{error}</p>}
    </div>
  )
}

export function PowerCouplingView({ snapshot, curveLineStyle, latestPointMarkerStyle, currentControls }: {
  snapshot: BackendSnapshot | null
  curveLineStyle?: CurveLineStyle
  latestPointMarkerStyle?: LatestPointMarkerStyle
  currentControls?: ReactNode
}) {
  const text = couplingPowerText(snapshot)
  return <DialogPortal>
    <section aria-label="功率耦合模式，按 Escape 退出" aria-modal="true" className="power-coupling" role="dialog" tabIndex={-1}>
      <div className="power-coupling__reading" style={{ "--power-font-width": `${155 / (text.length + 1)}vw` } as CSSProperties}>
        <output aria-label={`功率 ${text} W`} className="power-coupling__value"><NumericReadout value={text} /></output>
        <span className="power-coupling__unit">W</span>
      </div>
      <div className="power-coupling__chart">
        <PowerRealtimeChart snapshot={snapshot} curveLineStyle={curveLineStyle} latestPointMarkerStyle={latestPointMarkerStyle} smoothing={snapshot?.configuration?.powerSmoothing ?? true} displayScale={2} lineWidth={4} empty="" stretch />
      </div>
      {currentControls}
    </section>
  </DialogPortal>
}
