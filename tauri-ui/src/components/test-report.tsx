import { Fragment, useMemo, useState, type CSSProperties, type ReactNode } from "react"
import { ChevronDown } from "lucide-react"
import { DATA_METRICS, recordLabel, timeText, type DataDetail, type DataMetricKey, type DataPoint } from "@/lib/data-browser"
import { compactReading, metricDigits, readingChange, readingColumns } from "@/lib/report-readings"
import "./test-report.css"

type Props = {
  details: DataDetail[]
  metricKey: DataMetricKey
  current: number | undefined
  point?: DataPoint
  baselineIndex: number
  colors: string[]
  labels: string[]
  changeMetric: (key: DataMetricKey) => void
  children: ReactNode
}
type Metric = typeof DATA_METRICS[number]
type Column = ReturnType<typeof readingColumns>[number]

const shortNames: Partial<Record<DataMetricKey, string>> = {
  efficiencyPercent: "效率", peakWavelengthNm: "峰值", centroidNm: "质心",
}
const supplemental = (key: DataMetricKey) => key === "centroidNm" || key === "smsrDb"
const deltaUnit = (unit: string) => unit === "%" ? "百分点" : unit

function columnNames(columns: Column[]) {
  const records = columns.map(column => column.record)
  const stations = records.map(record => record.station)
  if (records.length === 1) return [stations[0] || "实测值"]
  const sameSn = records.every(record => record.sn && record.sn === records[0].sn)
  if (sameSn && stations.every(Boolean) && new Set(stations).size === stations.length) return stations
  const names = records.map(record => sameSn
    ? timeText(record.timeMs).slice(11, 16)
    : (record.sn || record.fileName).slice(-6))
  if (names.every(Boolean) && new Set(names).size === names.length) return names
  return columns.map(column => `记录 ${column.index + 1}`)
}

function SelectedReading({ metric, current, base, target }: {
  metric: Metric
  current?: number
  base: Column
  target?: Column
}) {
  const [relative, setRelative] = useState(false)
  const first = base.item?.[metric.key]
  const { delta, percent } = readingChange(first, target?.item?.[metric.key])
  const canSwap = percent != null
  const showPercent = relative && canSwap
  const value = compactReading(target ? delta : first, metricDigits(metric.key), !!target)
  const unit = target ? deltaUnit(metric.unit) : metric.unit
  const ratio = compactReading(percent, 2, true)
  const [main, mainUnit, sub, subUnit] = showPercent ? [ratio, "%", value, unit] : [value, unit, ratio, "%"]
  const amps = compactReading(current, 6)
  const title = canSwap ? "切换差值与相对变化" : target && first === 0 ? "基准为 0，相对变化不可计算" : undefined

  return (
    <button type="button" className="db-primary-reading" disabled={!canSwap} title={title}
      aria-pressed={canSwap ? showPercent : undefined} onClick={() => setRelative(!relative)}>
      <span className="db-reading-value" aria-live="polite" data-length={Math.min(main.length, 8)} data-unit={mainUnit}>
        {main}<small>{mainUnit}</small>
      </span>
      <span className="db-reading-reference">
        <b data-long={amps.length > 7}>{amps} A</b>
        <span>{shortNames[metric.key] ?? metric.label}{target && "变化"}</span>
        {target && <strong data-long={sub.length > 6 || subUnit === "百分点"}>{sub}<small>{subUnit}</small></strong>}
      </span>
    </button>
  )
}

function MeasurementRow({ metric, columns, active, enabled, onSelect }: {
  metric: Metric
  columns: Column[]
  active: boolean
  enabled: boolean
  onSelect: () => void
}) {
  const { key, label, unit } = metric
  const base = columns[0].item?.[key]
  const digits = metricDigits(key)
  return (
    <button type="button" className="db-measure-row" aria-pressed={active} disabled={!enabled}
      title={enabled ? `查看${label}曲线` : `未记录${label}`} onClick={onSelect}>
      <span>{shortNames[key] ?? label} <small>{unit}</small></span>
      {columns.map(({ record, item, status }, i) => {
        const measured = item?.[key]
        const { delta, percent } = readingChange(base, measured)
        const relative = base === 0 ? "基准为 0" : compactReading(percent, 6, true) + "%"
        const change = delta == null ? "缺少可比较的测点" :
          `${compactReading(delta, 6, true)} ${deltaUnit(unit)} · ${relative}`
        const raw = Number.isFinite(measured) ? `${measured} ${unit}` : item ? "缺测" : status
        const title = `${recordLabel(record)} · ${raw}${i && delta != null ? " · Δ " + change : ""}`
        return (
          <Fragment key={record.id}>
            <span className="db-measure-number" title={title}>
              {compactReading(measured, digits)}
              {columns.length > 2 && i > 0 && <small>{compactReading(delta, digits, true)}</small>}
            </span>
            {columns.length === 2 && i === 1 && <span className="db-measure-number" title={change}>
              {compactReading(delta, digits, true)}
            </span>}
          </Fragment>
        )
      })}
    </button>
  )
}

export function TestReport({ details, point, current, baselineIndex, labels, colors, metricKey, changeMetric, children }: Props) {
  const [targetId, setTargetId] = useState("")
  const [expanded, setExpanded] = useState(() => supplemental(metricKey))
  const columns = useMemo(() => readingColumns(details, current, point, baselineIndex), [details, current, point, baselineIndex])
  const available = useMemo(() => new Set(DATA_METRICS.filter(({ key }) =>
    details.some(({ points }) => points.some(p => Number.isFinite(p.currentA) && Number.isFinite(p[key])))
  ).map(metric => metric.key)), [details])
  if (!columns.length) return null

  const [base, ...others] = columns
  const target = others.find(column => column.record.id === targetId) ?? others[0]
  const names = columnNames(columns)
  const multiple = columns.length > 2
  const chosen = DATA_METRICS.find(m => m.key === metricKey)!
  const extras = DATA_METRICS.filter(m => supplemental(m.key) && available.has(m.key) && m.key !== metricKey)
  const metrics = DATA_METRICS.filter(m => !supplemental(m.key) || (available.has(m.key) && (expanded || m.key === metricKey)))

  return (
    <section className="db-measurements" aria-label="测试报告摘要">
      <div className="db-measure-layout">
        <section className="db-reading-panel" data-count={columns.length}>
          <SelectedReading key={metricKey} base={base} target={target} current={current} metric={chosen}/>
          <div className="db-measure-table" style={{ "--metrics": metrics.length } as CSSProperties}>
            <div className="db-measure-row db-measure-head">
              {extras.length ? (
                <button type="button" aria-expanded={expanded} title={(expanded ? "收起" : "显示") + extras.map(m => m.label).join("、")}
                  onClick={() => setExpanded(!expanded)}>指标<ChevronDown size={14}/></button>
              ) : <span>指标</span>}
              {columns.map(({ record, index, status }, i) => {
                const title = `${labels[index] || recordLabel(record)} · ${status}`
                const content = <>
                  {(multiple || names[i] !== record.station) && <i style={{ backgroundColor: colors[index] }} />}
                  <span>{multiple && !i ? "基准" : names[i]}</span>
                  {status !== "精确实测点" && <small>{status === "重复电流点" ? "重复" : status}</small>}
                </>
                return multiple && i !== 0 ? (
                  <button type="button" key={record.id} title={`查看相对基准的差值 · ${title}`}
                    aria-pressed={record.id === target.record.id} onClick={() => setTargetId(record.id)}>
                    {content}
                  </button>
                ) : <span key={record.id} title={title}>{content}</span>
              })}
              {columns.length === 2 && <span>差值</span>}
            </div>
            {metrics.map(metric => <MeasurementRow key={metric.key} metric={metric} columns={columns}
              active={metric.key === metricKey} enabled={available.has(metric.key)}
              onSelect={() => changeMetric(metric.key)} />)}
          </div>
        </section>
        <div className="db-measure-charts">{children}</div>
      </div>
    </section>
  )
}
