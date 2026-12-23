import { memo, type ReactNode } from "react"
import { Activity } from "lucide-react"
import { NumericReadout } from "@/components/numeric-readout"
import { formatFixedNumber, formatMeasurementAge, StatusDot } from "@/features/shared/controls"
import type { BackendSnapshot, DeviceSnapshot } from "@/lib/backend"
import { traceRevealedCurve } from "@/lib/chart-curve-reveal"
import { powerDisplayRows } from "@/lib/power-display"
import { InstrumentArt } from "./instrument-art"

type PowerRows = NonNullable<BackendSnapshot["measurements"]>["power"]

// Use the same trailing mean and interpolation as the full plot. Four earlier
// samples keep the first displayed value independent of the preview boundary.
const PowerTrace = memo(function PowerTrace({ rows, smoothing }: { rows?: PowerRows; smoothing: boolean }) {
  const history = rows?.slice(-124) ?? []
  // Do not connect the end of an earlier time base to a new acquisition.
  let first = history.length
  while (first > 0 && Number.isFinite(history[first - 1].elapsedS)
    && (first === history.length || history[first - 1].elapsedS < history[first].elapsedS)) first--
  const samples = powerDisplayRows(history.slice(first), smoothing).slice(-120)
  const key = smoothing ? "displayPowerW" : "powerW"
  const values = samples.flatMap(row => Number.isFinite(row[key]) ? [Number(row[key])] : [])
  if (!values.length) return <div className="meter-monitor__plot" aria-label="暂无功率曲线" />

  const lo = Math.min(...values), hi = Math.max(...values)
  const center = (lo + hi) / 2
  // Avoid magnifying tiny last-digit fluctuations to the full plot height.
  const span = Math.max((hi - lo) * 1.25, Math.abs(center) * 0.02, 0.002)
  const start = Number(samples[0].elapsedS)
  const end = Number(samples[samples.length - 1].elapsedS)
  const points = samples.map(row => {
    if (!Number.isFinite(row[key])) return null
    const fraction = end > start ? (Number(row.elapsedS) - start) / (end - start) : 1
    return { x: 240 * fraction, y: 50 - 100 * (Number(row[key]) - center) / span }
  })
  const path: string[] = []
  const last = traceRevealedCurve({
    moveTo: (x, y) => path.push(`M${x},${y}`),
    lineTo: (x, y) => path.push(`L${x},${y}`),
    bezierCurveTo: (a, b, c, d, x, y) => path.push(`C${a},${b} ${c},${d} ${x},${y}`),
  }, points, smoothing)
  return <div className="meter-monitor__plot">
    <svg viewBox="0 0 240 100" preserveAspectRatio="none" role="img" aria-label="近期功率曲线">
      <path d={path.join("")} vectorEffect="non-scaling-stroke" fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
      {last && <circle cx={last.x} cy={last.y} r="3.25" fill="currentColor" />}
    </svg>
  </div>
})

export function PowerMeterMonitor({ meter, rows, smoothing, applied, children }: {
  meter?: DeviceSnapshot; rows?: PowerRows; smoothing: boolean; applied: boolean; children: ReactNode
}) {
  const fault = applied && (meter?.state === "error" || meter?.quality === "saturated")
  const live = applied && !fault && meter?.running && meter.ready !== false && meter.quality === "live" && Number.isFinite(meter.powerW)
  const stale = applied && !fault && meter?.quality === "stale" && Number.isFinite(meter.powerW)
  const label = fault ? meter?.quality === "saturated" ? "读数饱和" : "读数异常"
    : live ? "采集中" : stale ? formatMeasurementAge(meter?.ageMs)
    : meter?.running ? "等待读数" : "未采集"
  const value = live || stale ? formatFixedNumber(meter?.powerW, 3) : "—"
  return <aside className="meter-monitor" aria-label="功率监测">
    <div className="meter-monitor__header">
      <strong><Activity aria-hidden="true" />{stale ? "最后读数" : "实时功率"}</strong>
      <span role="status" title={fault ? meter?.detail : live ? meter?.stable ? "已稳定" : "稳定中" : undefined}>
        <StatusDot state={fault ? "error" : live ? "running" : stale ? "connecting" : "idle"} />{label}
      </span>
    </div>
    <div className="meter-monitor__value">
      <div className="meter-monitor__reading" data-live={Boolean(live)} style={{ fontSize: `min(3.5rem, ${Math.min(19, 100 / value.length)}cqi)` }}>
        <NumericReadout value={value} /><span className="meter-monitor__unit">W</span>
      </div>
      <InstrumentArt kind="meter" />
    </div>
    <PowerTrace rows={live ? rows : undefined} smoothing={smoothing} />
    <div className="meter-monitor__commands">{children}</div>
  </aside>
}
