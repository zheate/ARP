import { useId, useState, type ReactNode } from "react"
import { ScanBarcode } from "lucide-react"
import { NativeSelect } from "@/components/native-select"
import { Input } from "@/components/ui/input"
import type { UpdateConfig } from "@/features/configuration/model"
import { agingInputTime, agingUnits, settleUnits, type agingSummary, type SettleUnit } from "@/lib/aging"
import type { agingRampFields } from "@/lib/aging-lanes"
import type { AppConfiguration } from "@/lib/backend"

function Parameter({ name, unit, children }: { name: string; unit?: string; children: ReactNode }) {
  return <label>
    <span>{name}</span>
    <span className="aging-field">{children}{unit && <span aria-hidden="true">{unit}</span>}</span>
  </label>
}

function AgingNumber({ id, name, unit, value, onChange, disabled, step = "any", min, max, error }: {
  id?: string; name: string; unit: string; value: number; onChange: (value: number) => void; disabled: boolean; step?: string
  min?: number; max?: number; error?: string
}) {
  // Keep the user's decimal prefix while the shared schedule is rounded to milliseconds.
  const [text, setText] = useState<string>()
  const shown = text ?? (value || (min === 0 && value === 0) ? String(value) : "")
  return <Input id={id} aria-label={name + " (" + unit + ")"} type="number" inputMode="decimal"
    min={min ?? (step === "any" ? 0 : step)} max={max} step={step} disabled={disabled}
    aria-invalid={error == null ? !Number.isFinite(value) || value <= 0 : !!error}
    title={shown ? shown + " " + unit : undefined} value={shown} onBlur={() => setText(undefined)}
    style={id && unit in settleUnits ? { fontSize: `clamp(.8125rem, ${175 / Math.max(1, shown.length)}cqi, 1.375em)` } : undefined}
    onChange={e => {
      setText(e.currentTarget.value)
      onChange(Number(e.currentTarget.value))
    }} />
}

export function StationSettleField({ plan: { schedule, settleError }, update, disabled }: StationFieldProps) {
  return <TimeParameter name="首点稳定时长" disabled={disabled} ms={schedule.settleMs ?? 0}
    unit={schedule.settleUnit ?? "s"} units={settleUnits} allowZero error={settleError}
    onTime={settleMs => update("agingSchedule", { ...schedule, settleMs })}
    onUnit={settleUnit => update("agingSchedule", { ...schedule, settleUnit })} />
}

export function StationRampFields({ fields, update, disabled }: {
  fields: ReturnType<typeof agingRampFields>; update: UpdateConfig; disabled: boolean
}) {
  return fields.map(({ key, locked, ...field }) => (
    <Parameter key={key + String(locked)} name={field.name} unit={field.unit}>
      <AgingNumber {...field} disabled={disabled || locked} onChange={value => update(key, value)} />
    </Parameter>
  ))
}

function TimeParameter<U extends SettleUnit>({ name, ms, unit, units = agingUnits, disabled, allowZero, error, onTime, onUnit }: {
  name: string; ms: number; unit: U; disabled: boolean
  units?: typeof agingUnits | typeof settleUnits; allowZero?: boolean; error?: string
  onTime: (ms: number) => void; onUnit: (unit: U) => void
}) {
  const id = useId()
  const displayed = agingInputTime(ms, unit)
  return <div className="aging-time-field">
    <label htmlFor={id}>{name}</label>
    <div className="aging-field">
      <AgingNumber key={unit} id={id} name={name} unit={unit} value={displayed} disabled={disabled}
        min={allowZero ? 0 : undefined} error={error}
        onChange={value => {
          if (value === displayed) return
          const next = Math.round(value * settleUnits[unit].ms)
          const invalid = allowZero && (value < 0 || (value > 0 && next === 0) || (unit === "s" && Number(value.toFixed(3)) !== value))
          onTime(invalid ? NaN : next)
        }} />
    </div>
    <NativeSelect aria-label={name + "单位"} value={unit} disabled={disabled}
      onChange={value => { if (value !== unit) onUnit(value as U) }}>
      {Object.entries(units).map(([key, item]) => <option key={key} value={key}>{item.label}</option>)}
    </NativeSelect>
  </div>
}

type StationFieldProps = {
  name: string; config: AppConfiguration; plan: ReturnType<typeof agingSummary>
  update: UpdateConfig; disabled: boolean
}

export function StationFields({ name, config, plan: { schedule }, update, disabled }: StationFieldProps) {
  return <>
    <label className="aging-product">
      <span>产品 SN</span>
      <span className="aging-scan aging-field">
        <ScanBarcode />
        <Input value={config.sn} aria-label={name + " 产品 SN"} placeholder="扫描或输入产品 SN" disabled={disabled}
          onChange={e => update("sn", e.currentTarget.value)} />
      </span>
    </label>
    <div className="aging-parameters">
      <Parameter name="老化电流" unit="A">
        <AgingNumber name="老化电流" unit="A" step="0.01" disabled={disabled} value={config.targetCurrentA}
          onChange={value => update("targetCurrentA", value)} />
      </Parameter>
      <TimeParameter name="老化时长" disabled={disabled} ms={schedule.durationMs} unit={schedule.durationUnit}
        onTime={durationMs => update("agingSchedule", { ...schedule, durationMs })}
        onUnit={durationUnit => update("agingSchedule", { ...schedule, durationUnit })} />
      <TimeParameter name="记录间隔" disabled={disabled} ms={schedule.intervalMs} unit={schedule.intervalUnit}
        onTime={intervalMs => update("agingSchedule", { ...schedule, intervalMs })}
        onUnit={intervalUnit => update("agingSchedule", { ...schedule, intervalUnit })} />
    </div>
  </>
}
