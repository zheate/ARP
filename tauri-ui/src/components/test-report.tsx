import { memo, useId, useMemo } from "react"
import { ArrowUpRight, Gauge, Waves, Zap, Activity } from "lucide-react"
import { ReportChart } from "@/components/report-chart"
import { numberText, type DataPoint } from "@/lib/data-browser"

/** Decorative interference pattern, separate from measured traces. */
export const SearchArtwork = memo(function SearchArtwork() {
  const id = useId()
  return (
    <svg viewBox="0 0 1400 250" preserveAspectRatio="none" aria-hidden="true" className="report-wave">
      <defs>
        <linearGradient id={id}>
          <stop stopColor="currentColor" stopOpacity=".75" />
          <stop offset=".31" stopColor="currentColor" stopOpacity="0" />
          <stop offset=".69" stopColor="currentColor" stopOpacity="0" />
          <stop offset="1" stopColor="currentColor" stopOpacity=".85" />
        </linearGradient>
      </defs>
      <g fill="none" stroke={`url(#${id})`} strokeWidth=".9">
        {Array.from({ length: 37 }, (_, i) => (
          <path key={i} d={`M-30 ${60 + i * 4} C140 ${340 - i * 6}, 212 ${-90 + i * 8}, 496 145
            S905 95, 1030 132 C1200 ${300 - i * 7}, 1260 ${-110 + i * 9}, 1440 ${92 + i * 3}`} />
        ))}
      </g>
    </svg>
  )
})

type Row = Record<string, number | null>
type Props = {
  points: DataPoint[]
  point?: DataPoint
  spectra: Row[]
  spectrumStatus: string
  pending: boolean
  error: string
  retry: () => void
  inspect: (view: "metrics" | "spectrum" | "multiSpectrum") => void
  select: (id: number) => void
}

export function TestReport({ points, point, spectra, spectrumStatus, pending, error, retry, inspect, select }: Props) {
  const power = useMemo(() => points.filter(p => Number.isFinite(p.powerW)).map(p => ({
    current: p.currentA, power: p.powerW, rowId: p.rowId,
  })), [points])
  const readouts = [
    ["功率", point?.powerW, "W", Zap],
    ["电压", point?.voltageV, "V", Activity],
    ["电光效率", point?.efficiencyPercent, "%", Gauge],
    ["峰值波长", point?.peakWavelengthNm, "nm", Waves],
  ] as const
  return (
    <section className="report-overview" aria-label="测试报告摘要">
      <div className="report-values">
        {readouts.map(([name, value, unit, Icon]) => (
          <div key={name}>
            <span><Icon size={16} />{name}</span>
            <strong>{numberText(value)}</strong> <small>{unit}</small>
          </div>
        ))}
      </div>
      <div className="report-plots">
        <section>
          <header>
            <h3>功率与电流</h3>
            <button onClick={() => inspect("metrics")}>指标曲线<ArrowUpRight size={15} /></button>
          </header>
          <div className="report-plot">
            {power.length ? <ReportChart data={power} xKey="current" power yLabel="功率 (W)"
              ariaLabel="报告功率电流曲线"
              lines={[{ key: "power", label: "功率", color: "var(--app-accent)", showPoints: true, lineWidth: 2.6 }]}
              annotations={point && point.powerW != null && Number.isFinite(point.powerW) ? [
                { x: point.currentA, y: point.powerW, label: numberText(point.currentA) + " A", color: "var(--app-accent)" },
              ] : []}
              onPointSelect={(rowIndex) => select(power[rowIndex].rowId)}
            /> : <div className="db-empty">没有有效功率数据</div>}
          </div>
          <div className="report-axis">电流 (A)</div>
        </section>
        <section>
          <header>
            <h3>实测光谱</h3>
            <button onClick={() => inspect("spectrum")}>光谱分析<ArrowUpRight size={15} /></button>
            <button onClick={() => inspect("multiSpectrum")}>多电流叠加<ArrowUpRight size={15} /></button>
          </header>
          <div className="report-plot">
            {pending ? <div className="db-empty">正在读取光谱…</div> : error ?
              <div className="db-empty" role="alert">{error}<button onClick={retry}>重新读取光谱</button></div>
              : spectra.length ? <ReportChart data={spectra} xKey="wavelengthNm" spectrumPoint={point} yLabel="原始强度"
                ariaLabel="报告实测光谱" lines={[{ key: "series0", label: "原始强度",
                  color: "var(--report-spectrum)", lineWidth: 2.5 }]} />
              : <div className="db-empty">{spectrumStatus === "重复电流点" ? "同一电流有多条光谱，请在多电流叠加中查看" : "此测点没有匹配的光谱"}</div>}
          </div>
          <div className="report-axis">波长 (nm)</div>
        </section>
      </div>
    </section>
  )
}
