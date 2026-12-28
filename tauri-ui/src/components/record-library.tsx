import { memo, useEffect, useLayoutEffect, useRef, useState } from "react"
import { TriangleAlert } from "lucide-react"
import {
  MAX_COMPARISONS,
  extractSummaryMetrics,
  flowLabel,
  recordLabel,
  timeText,
  validTestTime,
  type DataDetail,
  type DataPoint,
  type DataRecord,
} from "@/lib/data-browser"
import { compactReading, metricDigits } from "@/lib/report-readings"
import "./record-library.css"

type LibraryProps = {
  records: DataRecord[]
  active: boolean
  checked: string[]
  colorFor: (id: string) => string
  currentId?: string
  load: (record: DataRecord, spectra?: boolean) => Promise<DataDetail>
  onView: (record: DataRecord) => void
  onToggle: (record: DataRecord) => void
  emptyText: string
}

// Each column describes the same point, even when the best efficiency occurs elsewhere.
const columns = [
  ["powerW", "Pmax", "W", "最大功率"],
  ["voltageV", "Vf", "V", "电压"],
  ["efficiencyPercent", "WPE", "%", "电光效率"],
  ["peakWavelengthNm", "λp", "nm", "峰值波长"],
  ["fwhmNm", "FWHM", "nm", "半高全宽"],
  ["pibPercent", "PIB", "%", "PIB"],
] as const

type RowProps = Pick<LibraryProps, "active" | "load" | "onView" | "onToggle"> & {
  record: DataRecord
  checked: boolean
  current: boolean
  limit: boolean
  color?: string
}

const RecordRow = memo(function RecordRow({
  active, load, onView, onToggle, record, checked, current, limit, color,
}: RowProps) {
  const row = useRef<HTMLDivElement>(null)
  const [summary, setSummary] = useState<{ peak: DataPoint | null; error?: string }>()
  const readable = record.readStatus === "readable" && record.pointCount > 0
  useEffect(() => {
    if (!active || !readable || !row.current) return
    let cancelled = false
    // Only ask for lightweight details when the row enters the scroll viewport.
    const observer = new IntersectionObserver(entries => {
      if (cancelled || !entries.some(entry => entry.isIntersecting)) return
      observer.disconnect()
      setSummary(undefined)
      void load(record, false)
        .then(detail => {
          if (!cancelled) setSummary({ peak: extractSummaryMetrics(detail.points).maxPowerPoint })
        })
        .catch(reason => {
          if (!cancelled) setSummary({ peak: null, error: reason instanceof Error ? reason.message : String(reason) })
        })
    })
    observer.observe(row.current)
    return () => {
      cancelled = true
      observer.disconnect()
    }
  }, [active, readable, load, record])

  const peak = readable ? summary?.peak : null
  const error = record.readStatus === "error" ? record.error || "读取失败" : summary?.error
  const unavailable = !active ? "数据浏览不可用" : !readable && !checked ? "没有可比较的测试点"
    : limit && !checked ? `最多比较 ${MAX_COMPARISONS} 条记录` : ""
  const mode = record.testMode === "automatic" ? "自动测试" : record.testMode === "manual" ? "手动测试" : record.testMode
  const range = record.minimumCurrentA != null && record.maximumCurrentA != null
    ? `${compactReading(record.minimumCurrentA, 6)}–${compactReading(record.maximumCurrentA, 6)} A` : "未记录"
  const label = recordLabel(record)
  const title = [label, record.temperature, mode, flowLabel(record.flowStatus), `电流范围 ${range}`, error].filter(Boolean).join(" · ")
  const stamp = timeText(record.timeMs)
  const status = error ? "读取失败" : readable && !summary ? "…" : !record.pointCount ? "暂无测点" : "未记录功率"
  const readings = peak && columns.map(([key, , unit, name]) => {
    const value = peak[key]
    const detail = `${name} ${value != null && Number.isFinite(value) ? value + " " + unit : "未记录"}`
    return {
      key,
      text: compactReading(value, metricDigits(key)),
      detail: key === "powerW" ? `${detail} @ ${compactReading(peak.currentA, 6)} A` : detail,
    }
  })

  return (
    <div className="record-library-row" ref={row} data-current={current} data-checked={checked}>
      <label className="record-library-check" title={unavailable || (checked ? "移出对比" : "加入对比")}>
        <input type="checkbox" aria-label={`加入对比 ${label}`} checked={checked}
          style={{ accentColor: color }} disabled={!!unavailable} onChange={() => onToggle(record)} />
      </label>
      <button type="button" className="db-record-button" disabled={!active}
        aria-current={current || undefined} aria-label={`查看报告 ${label}`}
        aria-description={readings?.map(item => item.detail).join("，") || error || status}
        title={`查看报告 · ${title}`} onClick={() => onView(record)}>
        <span className="record-library-id">
          <strong>{record.sn || record.fileName}</strong>
          {record.flowStatus !== "completed" && <TriangleAlert size={14} aria-label={flowLabel(record.flowStatus)} />}
          <span>{record.station || "未记录"}</span>
          <span>{record.temperature || "—"}</span>
          <time title={stamp}>{validTestTime(record.timeMs) ? stamp.slice(5, 16) : stamp}</time>
        </span>
        {peak && readings ? (
          <span className="record-library-grid">
            {readings.map(({ key, text, detail }) => (
              <span key={key} title={detail}>
                {text}{key === "powerW" && <small> @ {compactReading(peak.currentA, 6)}</small>}
              </span>
            ))}
          </span>
        ) : <span className="record-library-status" role={error ? "status" : undefined}>{status}</span>}
      </button>
    </div>
  )
})

export function RecordLibrary({
  records, checked, currentId, active, colorFor, load, onView, onToggle, emptyText,
}: LibraryProps) {
  const viewport = useRef<HTMLDivElement>(null)
  const heading = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (viewport.current) viewport.current.scrollTop = 0
  }, [records])
  useLayoutEffect(() => {
    const list = viewport.current
    if (!active || !list || !currentId) return
    const row = list.querySelector<HTMLElement>('[data-current="true"]')
    if (!row) return
    // Scroll this list alone, leaving the workbench and any surrounding dialog in place.
    const top = row.offsetTop - (heading.current?.offsetHeight ?? 0)
    const bottom = row.offsetTop + row.offsetHeight
    if (top < list.scrollTop) list.scrollTop = top
    else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight
  }, [active, currentId])

  return (
    <div className="record-library" ref={viewport} role="region" aria-label="测试记录列表">
      {!records.length ? <p className="record-library-empty" role="status">{emptyText}</p> : <>
        <div className="record-library-grid record-library-heading" ref={heading}>
          {columns.map(([key, label, unit, name]) => (
            <span key={key} title={key === "powerW" ? "最大功率及对应电流" : name}>
              {label} <small>{unit}{key === "powerW" && " @ A"}</small>
            </span>
          ))}
        </div>
        {records.map(record => {
          const selected = checked.includes(record.id)
          return <RecordRow key={JSON.stringify([record.id, record.version])} record={record}
            checked={selected} current={record.id === currentId}
            color={selected ? colorFor(record.id) : undefined}
            limit={checked.length >= MAX_COMPARISONS} active={active}
            load={load} onView={onView} onToggle={onToggle} />
        })}
      </>}
    </div>
  )
}
