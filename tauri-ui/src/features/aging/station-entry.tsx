import { useId, useState, type ReactNode } from "react"
import { Clock3, ScanBarcode } from "lucide-react"
import { NativeSelect } from "@/components/native-select"
import { Input } from "@/components/ui/input"
import type { UpdateConfig } from "@/features/configuration/model"
import { agingInputTime, agingUnits, settleUnits, type agingSummary, type SettleUnit } from "@/lib/aging"
import type { agingRampFields, agingVoltage } from "@/lib/aging-lanes"
import type { AppConfiguration } from "@/lib/backend"
import { VoltageInput } from "./station-devices"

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

export function StationFields({ name, config, plan: { schedule }, update, disabled, children }: StationFieldProps & { children?: ReactNode }) {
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
      {children}
      <TimeParameter name="老化时长" disabled={disabled} ms={schedule.durationMs} unit={schedule.durationUnit}
        onTime={durationMs => update("agingSchedule", { ...schedule, durationMs })}
        onUnit={durationUnit => update("agingSchedule", { ...schedule, durationUnit })} />
      <TimeParameter name="记录间隔" disabled={disabled} ms={schedule.intervalMs} unit={schedule.intervalUnit}
        onTime={intervalMs => update("agingSchedule", { ...schedule, intervalMs })}
        onUnit={intervalUnit => update("agingSchedule", { ...schedule, intervalUnit })} />
    </div>
  </>
}

export function StationEntry({ voltage, warning, devices, children, ...fields }: StationFieldProps & {
  voltage: ReturnType<typeof agingVoltage>; warning: ReactNode; devices: ReactNode; children: ReactNode
}) {
  const { plan: { schedule, count }, update, disabled } = fields
  return <div className="aging-entry">
    {devices}
    <div className="aging-fields">
      <StationFields {...fields}>
        <Parameter name="输出电压" unit={voltage ? "V" : undefined}>
          {voltage ? <VoltageInput voltage={voltage} update={update} disabled={disabled} />
            : <Input aria-label="输出电压 (V)" value="不适用" title="CH341 不支持设置电压" disabled readOnly />}
        </Parameter>
      </StationFields>
      <div className="aging-schedule">
        {warning || <>
          <div className="aging-plan" title="实际电流达标后计时，按记录间隔记录功率，到期记录末次功率">
            <Clock3 /><span>预计记录 <strong>{count}</strong> 个点</span>
          </div>
          <div className="aging-ruler" aria-hidden="true">
            <span>0 {agingUnits[schedule.durationUnit].label}</span>
            <span>{agingInputTime(schedule.durationMs, schedule.durationUnit)} {agingUnits[schedule.durationUnit].label}</span>
          </div>
        </>}
      </div>
      <footer className="aging-start">{children}</footer>
    </div>
  </div>
}
