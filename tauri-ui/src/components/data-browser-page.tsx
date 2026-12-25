import { createPortal } from "react-dom"
import { busyInteraction } from "@/components/busy-interaction"
import { NativeSelect } from "@/components/native-select"
import { ThermalAnalysis } from "@/components/thermal-analysis"
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react"
import {
  History,
  ChevronDown,
  TriangleAlert,
  Ellipsis,
  Layers,
  FileText,
  Table2,
  Waves,
  ChartSpline,
  ArrowLeftRight,
  BarChart3,
  ChevronLeft,
  ChevronRight,
  Database,
  FolderOpen,
  ArrowLeft,
  ArrowRight,
  FileChartColumn,
  ScanLine,
  RefreshCw,
  X,
} from "lucide-react"
import { open as openDialog } from "@tauri-apps/plugin-dialog"
import { openPath, revealItemInDir } from "@tauri-apps/plugin-opener"
import { Button } from "@/components/ui/button"
import {
  ReportChart,
  type ReportLine,
} from "@/components/report-chart"
import { SpectralWaterfallChart } from "@/components/spectral-waterfall-chart"
import { Characterization, useCharacterization } from "@/components/data-browser-characterization"
import { ProductHistory, useSnHistory } from "@/components/data-browser-history"
import { TestConditionDiff } from "@/components/data-browser-conditions"
import { sendBackendRequest } from "@/lib/backend"
import { openResultFile } from "@/lib/result-file"
import {
  DATA_METRICS,
  MAX_COMPARISONS,
  SERIES_COLORS,
  comparisonLabels,
  dateBounds,
  extractSummaryMetrics,
  flowLabel,
  latestReportForSn,
  measuredCurrentMatch,
  metricChartRows,
  metricComparisonRows,
  numberText,
  recordLabel,
  requestGuard,
  spectrumChartRows,
  timeText,
  type DataDetail,
  type DataList,
  type DataMetricKey,
  type DataRecord,
  type SpectrumSeries,
} from "@/lib/data-browser"
import "@fontsource/ibm-plex-sans/latin-400.css"
import "@fontsource/ibm-plex-sans/latin-600.css"
import { SearchArtwork, TestReport } from "./test-report"
import "./data-browser.css"

const DIRECTORY_KEY = "power-test.data-browser.directory.v1"
const PAGE_SIZE = 50
const EMPTY_DETAILS: DataDetail[] = []
type CurveView = "metrics" | "spectrum" | "multiSpectrum" | "evolution"
type DetailLoader = (
  record: DataRecord,
  spectra?: boolean,
) => Promise<DataDetail>
function storedDirectory() {
  try {
    return localStorage.getItem(DIRECTORY_KEY) ?? ""
  } catch {
    return ""
  }
}
function message(error: unknown) {
  return error instanceof Error ? error.message : String(error)
}
function finite(value: number | null | undefined): value is number {
  return value != null && Number.isFinite(value)
}
function recordKey(record: DataRecord) {
  return JSON.stringify([record.id, record.version])
}
function modeText(mode: string) {
  return (
    ({ automatic: "自动测试", manual: "手动测试" } as Record<string, string>)[
      mode
    ] ||
    mode ||
    "未记录"
  )
}
function currentRange(record: DataRecord) {
  return finite(record.minimumCurrentA) && finite(record.maximumCurrentA)
    ? `${numberText(record.minimumCurrentA, 2)}–${numberText(record.maximumCurrentA, 2)} A`
    : "未记录"
}
function signed(value: number | null) {
  return finite(value)
    ? `${value > 0 ? "+" : ""}${numberText(value)}`
    : "不可计算"
}

// Use the original spectrum index so hiding one trace never recolors its neighbors.
function spectrumColor(index: number) {
  return SERIES_COLORS[index] ?? `hsl(${(index * 137.508 + 25) % 360}, 65%, 48%)`
}

function SpectrumPicker({ spectra, selected, onChange }: {
  spectra: SpectrumSeries[]
  selected: number[]
  onChange: (indices: number[]) => void
}) {
  const counts = new Map<string, number>()
  for (const spectrum of spectra) {
    const key = spectrum.currentA.toFixed(6)
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }
  const checked = new Set(selected)
  return (
    <div className="db-spectrum-choices" role="group" aria-label="叠加电流">
      <div>
        <strong>叠加电流</strong>
        <button onClick={() => onChange(spectra.map((_, i) => i))}>全选</button>
        <button onClick={() => onChange([])}>清空</button>
      </div>
      <div>
        {spectra.map(({ currentA }, index) => (
          <label key={index}>
            <input type="checkbox" checked={checked.has(index)}
              style={{ accentColor: spectrumColor(index) }}
              onChange={() => onChange(checked.has(index)
                ? selected.filter(i => i !== index)
                : [...selected, index].sort((a, b) => a - b))}
            />
            {numberText(currentA, 3)} A
            {(counts.get(currentA.toFixed(6)) ?? 0) > 1 && ` · 光谱 ${index + 1}`}
          </label>
        ))}
      </div>
    </div>
  )
}

function PointNavigator({
  values,
  index,
  onChange,
  onPeak,
  comparing,
}: {
  values: number[]
  index: number
  onPeak?: () => void
  onChange: (index: number) => void
  comparing: boolean
}) {
  const label = comparing ? "当前比较电流" : "当前测试点"
  return (
    <div className="db-point-navigator" aria-label="定位实测点">
      {onPeak ? (
        <Button size="sm" variant="outline" onClick={onPeak}>定位最大功率</Button>
      ) : <span>{comparing ? "比较电流" : "切换测点"}</span>}
      <Button
        size="sm"
        variant="ghost"
        aria-label="上一个实测点"
        disabled={index <= 0}
        onClick={() => onChange(index - 1)}
      >
        <ChevronLeft size={15} />
      </Button>
      <input
        type="range"
        style={{ backgroundSize: `${100 * index / Math.max(1, values.length - 1)}% 4px, 100% 4px` }}
        aria-label="实测点位置"
        min={0}
        max={Math.max(0, values.length - 1)}
        step={1}
        value={Math.max(0, index)}
        disabled={values.length < 2}
        onChange={(event) => onChange(Number(event.target.value))}
      />
      <Button
        size="sm"
        variant="ghost"
        aria-label="下一个实测点"
        disabled={index >= values.length - 1 || !values.length}
        onClick={() => onChange(index + 1)}
      >
        <ChevronRight size={15} />
      </Button>
      <NativeSelect
        aria-label={label}
        value={Math.max(0, index)}
        disabled={!values.length}
        onChange={(value) => onChange(Number(value))}
      >
        {values.map((current, position) => (
          <option key={position} value={position}>
            #{position + 1} · {numberText(current, comparing ? 6 : 3)} A
          </option>
        ))}
      </NativeSelect>
      <span className="db-point-count">
        {values.length ? index + 1 : 0} / {values.length}
      </span>
    </div>
  )
}

/** Versioned, bounded page-local cache. List summaries and detail owners share in-flight reads. */
function useDetailLoader(refresh: number): DetailLoader {
  const cache = useMemo(
    () => ({
      generation: refresh,
      points: new Map<string, DataDetail>(),
      spectra: new Map<string, DataDetail>(),
      pending: new Map<string, Promise<DataDetail>>(),
    }),
    [refresh],
  )
  return useCallback(
    (record: DataRecord, spectra = false) => {
      const key = recordKey(record)
      const cached =
        cache.spectra.get(key) ?? (!spectra ? cache.points.get(key) : undefined)
      if (cached) return Promise.resolve(cached)
      const requestKey = `${key}:${spectra}`
      const pending =
        cache.pending.get(`${key}:true`) ?? cache.pending.get(requestKey)
      if (pending) return pending
      const request = sendBackendRequest("dataBrowser.inspect", {
        ...(record.storage === "database"
          ? { recordId: record.id }
          : { path: record.sourcePath, version: record.version }),
        includeSpectra: spectra,
      })
        .then((detail) => {
          // Keep arrays in a small separate cache; list summaries never retain spectra.
          const { spectra: _spectra, ...plain } = detail
          cache.points.set(key, plain)
          if (spectra) cache.spectra.set(key, detail)
          while (cache.points.size > 120)
            cache.points.delete(cache.points.keys().next().value!)
          while (cache.spectra.size > 10)
            cache.spectra.delete(cache.spectra.keys().next().value!)
          return detail
        })
        .finally(() => cache.pending.delete(requestKey))
      cache.pending.set(requestKey, request)
      return request
    },
    [cache],
  )
}

const RecordRow = memo(function RecordRow({
  record,
  checked,
  limit,
  active,
  load,
  onView,
  onToggle,
}: {
  record: DataRecord
  checked: boolean
  limit: boolean
  active: boolean
  load: DetailLoader
  onView: (record: DataRecord) => void
  onToggle: (record: DataRecord) => void
}) {
  const element = useRef<HTMLDivElement>(null)
  const [summary, setSummary] = useState<ReturnType<
    typeof extractSummaryMetrics
  > | null>(null)
  const [error, setError] = useState("")
  useEffect(() => {
    if (!active || record.readStatus !== "readable" || !element.current) return
    let cancelled = false
    // Only visible rows request lightweight details, never an entire directory's workbooks.
    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return
      observer.disconnect()
      setSummary(null)
      setError("")
      void load(record)
        .then((detail) => {
          if (!cancelled) setSummary(extractSummaryMetrics(detail.points))
        })
        .catch((reason) => {
          if (!cancelled) setError(message(reason))
        })
    })
    observer.observe(element.current)
    return () => {
      cancelled = true
      observer.disconnect()
    }
  }, [active, record, load])
  const peak = summary?.maxPowerPoint
  const disabledReason = !active
    ? "数据浏览不可用"
    : record.readStatus === "error" || !record.pointCount
      ? "没有可比较的测试点"
      : limit && !checked
        ? "最多比较 5 条记录"
        : "加入对比"
  return (
    <div ref={element} className="db-record-item" data-selected={checked}>
      <span className="db-check" title={disabledReason}>
        <input
          type="checkbox"
          aria-label={`加入对比 ${recordLabel(record)}`}
          checked={checked}
          disabled={
            !active ||
            record.readStatus === "error" ||
            !record.pointCount ||
            (limit && !checked)
          }
          onChange={() => onToggle(record)}
        />
      </span>
      <button
        className="db-record-button"
        disabled={!active}
        onClick={() => onView(record)}
        aria-label={`查看报告 ${recordLabel(record)}`}
        title={`查看报告 · ${recordLabel(record)} · ${flowLabel(record.flowStatus)} · 电流范围 ${currentRange(record)}${error ? ` · ${error}` : ""}`}
      >
        <span className="archive-product"><strong>{record.sn || record.fileName}</strong></span>
        <time>{timeText(record.timeMs)}</time>
        <span>{record.station || "未记录"}</span>
        <span>{record.temperature || "—"}</span>
        <span>{modeText(record.testMode)}</span>
        <span className="archive-peak" title={peak ? `最大功率对应 ${numberText(peak.currentA)} A` : undefined}>
          {record.readStatus === "error" || error ? "读取失败" : !summary ? "…" :
            finite(peak?.powerW) ? <>{numberText(peak.powerW)} <small>W</small></> : "—"}
        </span>
        <span className="archive-go" aria-hidden="true"><ChevronRight size={16} /></span>
      </button>
    </div>
  )
})

export const DataBrowserPage = memo(function DataBrowserPage({
  toolbarHost,
  visible,
  defaultDirectory,
  enabled,
  disabledReason,
}: {
  toolbarHost: HTMLDivElement | null
  visible: boolean
  defaultDirectory: string
  enabled: boolean
  disabledReason?: string
}) {
  const [source, setSource] = useState<"database" | "excel">("database")
  const [root, setRoot] = useState(storedDirectory)
  const [directoryDraft, setDirectoryDraft] = useState(storedDirectory)
  const [sourceOpen, setSourceOpen] = useState(false)
  const [sn, setSn] = useState("")
  const [station, setStation] = useState("")
  const [status, setStatus] = useState("")
  const [testMode, setTestMode] = useState("")
  const [dateMode, setDateMode] = useState("all")
  const [from, setFrom] = useState("")
  const [to, setTo] = useState("")
  const [page, setPage] = useState(1)
  const [refresh, setRefresh] = useState(0)
  const [listing, setListing] = useState<DataList | null>(null)
  const [listBusy, setListBusy] = useState(false)
  const [listError, setListError] = useState("")
  const [currentRecord, setCurrentRecord] = useState<DataRecord | null>(null)
  const [singleDetail, setSingleDetail] = useState<DataDetail | null>(null)
  const [detailBusy, setDetailBusy] = useState(false)
  const [detailError, setDetailError] = useState("")
  const [pointRows, setPointRows] = useState<Record<string, number>>({})
  const [compareRecordIds, setCompareRecordIds] = useState<string[]>([])
  const [baselineRecordId, setBaselineRecordId] = useState<string | null>(null)
  const [recordColorMap, setRecordColorMap] = useState<Record<string, string>>(
    {},
  )
  const [compareDetails, setCompareDetails] = useState<DataDetail[]>([])
  const [compareBusy, setCompareBusy] = useState(false)
  const [compareError, setCompareError] = useState("")
  const [compareCurrent, setCompareCurrent] = useState<number | null>(null)
  const [comparing, setComparing] = useState(false)
  const [historySn, setHistorySn] = useState<string | null>(null)
  const historyMode = historySn !== null && historySn === currentRecord?.sn && !comparing
  const [tab, setTab] = useState<"report" | "curves" | "points" | "info">("report")
  const [curveView, setCurveView] = useState<CurveView>("metrics")
  const [thermalEnabled, setThermalEnabled] = useState(false)
  const [singleMetric, setSingleMetric] = useState<DataMetricKey>("powerW")
  const [compareMetric, setCompareMetric] = useState<DataMetricKey>("powerW")
  const [spectrumDetails, setSpectrumDetails] = useState<DataDetail[]>([])
  const [spectraBusy, setSpectraBusy] = useState(false)
  const [spectraError, setSpectraError] = useState("")
  const [spectraRetry, setSpectraRetry] = useState(0)
  const [spectrumChoices, setSpectrumChoices] = useState<
    Record<string, number[]>
  >({})
  const [reportOpen, setReportOpen] = useState(false)
  const reading = comparing || reportOpen
  const sourceAnchor = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!sourceOpen) return
    if (!visible || reading) {
      setSourceOpen(false)
      return
    }
    function dismiss(event: Event) {
      if (!sourceAnchor.current?.contains(event.target as Node)) setSourceOpen(false)
    }
    function escape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.defaultPrevented) return
      setSourceOpen(false)
      sourceAnchor.current?.querySelector("button")?.focus()
    }
    document.addEventListener("pointerdown", dismiss, true)
    document.addEventListener("focusin", dismiss)
    document.addEventListener("keydown", escape)
    return () => {
      document.removeEventListener("pointerdown", dismiss, true)
      document.removeEventListener("focusin", dismiss)
      document.removeEventListener("keydown", escape)
    }
  }, [sourceOpen, visible, reading])
  const [submission, setSubmission] = useState(0)
  const openExact = useRef(false)
  const searchBox = useRef<HTMLInputElement>(null)
  const [lookupNote, setLookupNote] = useState("")
  const [fileBusy, setFileBusy] = useState(false)
  const [importBusy, setImportBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [importWarnings, setImportWarnings] = useState<string[]>([])
  const importLock = useRef(false)
  const fileLock = useRef(false)
  const listGuard = useRef(requestGuard())
  const scanStamp = useRef("")
  const recordRegistry = useRef(new Map<string, DataRecord>())
  const filteredIndex = useRef<{
    key: string
    result: DataList
    records: DataRecord[]
  } | null>(null)
  const detailScroll = useRef<HTMLDivElement>(null)
  const recordsScroll = useRef<HTMLDivElement>(null)
  const loadDetail = useDetailLoader(refresh)
  const history = useSnHistory(currentRecord?.sn ?? "", visible && enabled && reportOpen && !comparing, refresh)
  const demoComparisonPending = useRef(
    typeof window !== "undefined" &&
      new URLSearchParams(window.location.search).get("demo") === "1" &&
      new URLSearchParams(window.location.search).get("compare") === "1",
  )

  useEffect(() => {
    if (!visible || !enabled || reading) return
    searchBox.current?.focus({ preventScroll: true })
    searchBox.current?.select()
  }, [visible, enabled, reading])
  useEffect(() => {
    if (!root && defaultDirectory) {
      setRoot(defaultDirectory)
      setDirectoryDraft(defaultDirectory)
    }
  }, [root, defaultDirectory])
  useEffect(() => {
    if (visible) setRefresh((value) => value + 1)
  }, [visible])
  useEffect(() => {
    if (detailScroll.current) detailScroll.current.scrollTop = 0
    if (tab === "points" && !historyMode && !comparing) {
      detailScroll.current?.querySelector('.db-point-table tr[data-selected="true"]')?.scrollIntoView({ block: "nearest" })
    }
  }, [currentRecord?.id, comparing, tab, historyMode, curveView, detailBusy])
  useEffect(() => {
    if (recordsScroll.current) recordsScroll.current.scrollTop = 0
  }, [page, sn, status, station, testMode, dateMode, from, to])

  useEffect(() => {
    const guard = listGuard.current,
      ticket = guard.next()
    if (!visible || !enabled || (source === "excel" && !root)) {
      openExact.current = false
      setListBusy(false)
      return
    }
    setListBusy(true)
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const dates = dateBounds(dateMode, from, to)
          const stamp = `${source}|${root}|${refresh}`
          const params = {
            source,
            rootPath: root,
            sn,
            station,
            status,
            ...dates,
          }
          let result: DataList
          if (testMode) {
            // The existing contract has no test-mode filter. Filter all matching summary pages locally.
            const indexKey = JSON.stringify([params, refresh])
            let index = filteredIndex.current
            if (index?.key !== indexKey) {
              const first = await sendBackendRequest(
                "dataBrowser.list",
                {
                  ...params,
                  refresh: scanStamp.current !== stamp,
                  page: 1,
                  pageSize: 200,
                },
              )
              const records = [...first.records]
              for (let next = 2; next <= first.pageCount; next++) {
                if (!guard.current(ticket)) return
                const batch = await sendBackendRequest(
                  "dataBrowser.list",
                  { ...params, refresh: false, page: next, pageSize: 200 },
                )
                records.push(...batch.records)
              }
              index = { key: indexKey, result: first, records }
              if (guard.current(ticket)) filteredIndex.current = index
            }
            const records = index.records.filter((record) =>
              testMode === "unrecorded"
                ? !record.testMode
                : record.testMode === testMode,
            )
            const pageCount = Math.max(
                1,
                Math.ceil(records.length / PAGE_SIZE),
              ),
              currentPage = Math.min(page, pageCount)
            result = {
              ...index.result,
              total: records.length,
              pageCount,
              page: currentPage,
              records: records.slice(
                (currentPage - 1) * PAGE_SIZE,
                currentPage * PAGE_SIZE,
              ),
            }
          } else {
            result = await sendBackendRequest("dataBrowser.list", {
              ...params,
              refresh: scanStamp.current !== stamp,
              page,
              pageSize: PAGE_SIZE,
            })
          }
          if (!guard.current(ticket)) return
          scanStamp.current = stamp
          for (const record of result.records)
            recordRegistry.current.set(record.id, record)
          setListError("")
          setListing(result)
          setPage(result.page)
          if (demoComparisonPending.current && result.records.length >= 2) {
            demoComparisonPending.current = false
            const records = result.records
              .filter(
                (record) =>
                  record.readStatus === "readable" && record.pointCount > 0,
              )
              .slice(0, MAX_COMPARISONS)
            setCompareRecordIds(records.map((record) => record.id))
            setBaselineRecordId(records[0]?.id ?? null)
            setRecordColorMap(
              Object.fromEntries(
                records.map((record, index) => [
                  record.id,
                  SERIES_COLORS[index],
                ]),
              ),
            )
            setComparing(records.length >= 2)
            setTab("curves")
            setCurveView("metrics")
          }
          if (openExact.current) {
            const exact = await latestReportForSn(sn, result, async next => {
              if (testMode) {
                return filteredIndex.current?.records.slice((next - 1) * PAGE_SIZE, next * PAGE_SIZE) ?? []
              }
              const more = await sendBackendRequest("dataBrowser.list", {
                ...params, refresh: false, page: next, pageSize: PAGE_SIZE,
              })
              return more.records
            }, () => guard.current(ticket))
            if (!guard.current(ticket)) return
            openExact.current = false
            if (exact) viewRecord(exact)
            else if (result.total) setLookupNote("未找到完全匹配的 SN")
          } else {
            setCurrentRecord(previous => {
              const updated = result.records.find(record => record.id === previous?.id)
              return updated && previous && recordKey(previous) !== recordKey(updated) ? updated : previous
            })
          }
        } catch (error) {
          if (guard.current(ticket)) {
            openExact.current = false
            setListError(message(error))
            setListing(null)
          }
        } finally {
          if (guard.current(ticket)) setListBusy(false)
        }
      })()
    }, openExact.current ? 0 : 250)
    return () => {
      clearTimeout(timer)
      guard.invalidate()
    }
  }, [
    visible,
    enabled,
    source,
    root,
    sn,
    station,
    status,
    testMode,
    dateMode,
    from,
    to,
    page,
    refresh,
    submission,
  ])

  // Viewing a record has no dependency on basket selection, baseline, metric or spectrum mode.
  useEffect(() => {
    let cancelled = false
    setDetailError("")
    setDetailBusy(false)
    if (!visible || !enabled || !reportOpen || !currentRecord) {
      setSingleDetail(null)
      return
    }
    setSingleDetail(null)
    setDetailBusy(true)
    void loadDetail(currentRecord)
      .then((detail) => {
        if (!cancelled) setSingleDetail(detail)
      })
      .catch((error) => {
        if (!cancelled) setDetailError(message(error))
      })
      .finally(() => {
        if (!cancelled) setDetailBusy(false)
      })
    return () => {
      cancelled = true
    }
  }, [visible, enabled, reportOpen, currentRecord, loadDetail])

  const compareTargets = useMemo(
    () =>
      compareRecordIds.flatMap((id) => {
        const record =
          listing?.records.find((item) => item.id === id) ??
          recordRegistry.current.get(id)
        return record ? [record] : []
      }),
    [compareRecordIds, listing],
  )
  const singleTargets = useMemo(
    () => (currentRecord ? [currentRecord] : []),
    [currentRecord],
  )
  const targets = comparing ? compareTargets : singleTargets
  useEffect(() => {
    let cancelled = false
    setCompareError("")
    setCompareBusy(false)
    if (!visible || !enabled || !comparing || compareTargets.length < 2) return
    setCompareBusy(true)
    void Promise.all(compareTargets.map((record) => loadDetail(record)))
      .then((details) => {
        if (!cancelled) setCompareDetails(details)
      })
      .catch((error) => {
        if (!cancelled) setCompareError(message(error))
      })
      .finally(() => {
        if (!cancelled) setCompareBusy(false)
      })
    return () => {
      cancelled = true
    }
  }, [visible, enabled, comparing, compareTargets, loadDetail])

  const needsSpectra = reading && !historyMode && (tab === "report" || (tab === "curves" && curveView !== "metrics"))
  useEffect(() => {
    let cancelled = false
    setSpectraBusy(false)
    setSpectraError("")
    if (!visible || !enabled || !needsSpectra || !targets.length) return
    setSpectraBusy(true)
    setSpectrumDetails([])
    // A missing spectrum from one record must not hide the others.
    void Promise.allSettled(targets.map((record) => loadDetail(record, true)))
      .then((results) => {
        if (cancelled) return
        setSpectrumDetails(
          results.flatMap((result) =>
            result.status === "fulfilled" ? [result.value] : [],
          ),
        )
        setSpectraError(
          results
            .flatMap((result, index) =>
              result.status === "rejected"
                ? [`${recordLabel(targets[index])}：${message(result.reason)}`]
                : [],
            )
            .join("；"),
        )
      })
      .finally(() => {
        if (!cancelled) setSpectraBusy(false)
      })
    return () => {
      cancelled = true
    }
  }, [visible, enabled, needsSpectra, targets, loadDetail, spectraRetry])

  function resetSelection() {
    openExact.current = false
    setLookupNote("")
    setReportOpen(false)
    listGuard.current.invalidate()
    setListing(null)
    setCurrentRecord(null)
    setSingleDetail(null)
    setCompareDetails([])
    setSpectrumDetails([])
    setCompareRecordIds([])
    setBaselineRecordId(null)
    setComparing(false)
    setHistorySn(null)
    setCompareCurrent(null)
    setPointRows({})
    setSpectrumChoices({})
    setPage(1)
    setStation("")
    setStatus("")
    setTestMode("")
    setTab("curves")
    setCurveView("metrics")
    recordRegistry.current.clear()
    filteredIndex.current = null
  }
  function changeSource(next: "database" | "excel") {
    if (next === source) return
    resetSelection()
    setSource(next)
    setNotice("")
    setImportWarnings([])
  }
  function applyDirectory(value: string) {
    if (!enabled || listBusy || importLock.current) return
    const next = value.trim()
    if (!next) {
      setListError("请输入或选择数据目录")
      return
    }
    resetSelection()
    setRoot(next)
    setDirectoryDraft(next)
    setRefresh((value) => value + 1)
    try {
      localStorage.setItem(DIRECTORY_KEY, next)
    } catch {
      /* Keep this session's directory. */
    }
  }
  async function chooseDirectory() {
    try {
      const path = await openDialog({
        directory: true,
        multiple: false,
        title: "选择测试 Excel 目录",
        defaultPath: root || undefined,
      })
      if (typeof path === "string") applyDirectory(path)
    } catch (error) {
      setListError(message(error))
    }
  }
  async function importRecords() {
    if (importLock.current || listBusy || !enabled || !root) return
    importLock.current = true
    setImportBusy(true)
    try {
      const result = await sendBackendRequest("dataBrowser.import", { rootPath: root })
      resetSelection()
      setSource("database")
      setRefresh((value) => value + 1)
      setNotice(
        `已导入 ${result.imported} 条 · 跳过 ${result.skipped} 条重复、未完成或无有效数据的记录`,
      )
      setImportWarnings(result.warnings)
    } catch (error) {
      setNotice(`导入未完成：${message(error)}`)
    } finally {
      importLock.current = false
      setImportBusy(false)
    }
  }
  function toggleCompare(record: DataRecord) {
    if (!enabled) return
    if (compareRecordIds.includes(record.id)) {
      const next = compareRecordIds.filter((id) => id !== record.id)
      setCompareRecordIds(next)
      if (baselineRecordId === record.id) setBaselineRecordId(next[0] ?? null)
      if (next.length < 2 && comparing) {
        setComparing(false)
        setTab("curves")
        setCurveView("metrics")
      }
    } else if (compareRecordIds.length < MAX_COMPARISONS) {
      recordRegistry.current.set(record.id, record)
      const used = new Set(compareRecordIds.map((id) => recordColorMap[id]))
      const remembered = recordColorMap[record.id]
      const color =
        remembered && !used.has(remembered)
          ? remembered
          : SERIES_COLORS.find((value) => !used.has(value))!
      setRecordColorMap((previous) => ({ ...previous, [record.id]: color }))
      setCompareRecordIds((previous) => [...previous, record.id])
      if (!baselineRecordId) setBaselineRecordId(record.id)
    } else {
      setNotice("最多比较 5 条记录")
    }
  }
  function clearCompare() {
    setCompareRecordIds([])
    setBaselineRecordId(null)
    setComparing(false)
    setTab("curves")
    setCurveView("metrics")
  }
  function returnToSearch() {
    setReportOpen(false)
    setComparing(false)
    setHistorySn(null)
    setCurrentRecord(null)
    setSpectrumDetails([])
    setSingleDetail(null)
    setNotice("")
  }
  function viewRecord(record: DataRecord) {
    openExact.current = false
    setSourceOpen(false)
    setReportOpen(true)
    setNotice("")
    if (currentRecord !== record) {
      setDetailBusy(true)
      setSingleDetail(null)
      setSpectrumDetails([])
    }
    setLookupNote("")
    recordRegistry.current.set(record.id, record)
    setHistorySn(null)
    setCurrentRecord(record)
    setComparing(false)
    setTab("report")
    setCurveView("metrics")
  }
  async function fileAction(record: DataRecord, locate: boolean) {
    if (fileLock.current || !record.sourcePath) return
    fileLock.current = true
    setFileBusy(true)
    setNotice("")
    try {
      if (locate) {
        await revealItemInDir(record.sourcePath)
        setNotice("已在文件夹中显示原始 Excel")
      } else {
        const result = await openResultFile(
          record.sourcePath,
          openPath,
          revealItemInDir,
        )
        setNotice(
          result.status === "revealed"
            ? `已定位文件：${result.openError}`
            : "已打开原始 Excel",
        )
      }
    } catch (error) {
      setNotice(`原始 Excel 无法打开：${message(error)}。已存档数据仍可查看。`)
    } finally {
      fileLock.current = false
      setFileBusy(false)
    }
  }
  function filter(change: () => void) {
    openExact.current = false
    setLookupNote("")
    listGuard.current.invalidate()
    change()
    setPage(1)
  }
  function selectPoint(rowId: number) {
    if (currentRecord)
      setPointRows((previous) => ({ ...previous, [currentRecord.id]: rowId }))
  }

  const details = useMemo(
    () =>
      comparing
        ? compareDetails
        : singleDetail
          ? [singleDetail]
          : EMPTY_DETAILS,
    [comparing, compareDetails, singleDetail],
  )
  const busy = comparing ? compareBusy : detailBusy
  const error = comparing ? compareError : detailError
  const detail = singleDetail
  const validPoints = useMemo(
    () => detail?.points.filter((point) => finite(point.currentA)) ?? [],
    [detail],
  )
  const peakPoint = useMemo(() => extractSummaryMetrics(validPoints).maxPowerPoint, [validPoints])
  const currentPoint =
    validPoints.find(
      (point) => point.rowId === pointRows[currentRecord?.id ?? ""],
    ) ?? peakPoint ?? validPoints[0]
  const availableMetrics = useMemo(
    () =>
      DATA_METRICS.filter((metric) =>
        details.some((item) =>
          item.points.some(
            (point) => finite(point.currentA) && finite(point[metric.key]),
          ),
        ),
      ),
    [details],
  )
  const requestedMetric = comparing ? compareMetric : singleMetric
  const metric =
    availableMetrics.find((item) => item.key === requestedMetric) ??
    availableMetrics[0] ??
    DATA_METRICS[0]
  const metricKey = metric.key
  const analysis = useCharacterization(detail, metricKey)
  const changeMetric = (value: DataMetricKey) =>
    comparing ? setCompareMetric(value) : setSingleMetric(value)
  const labels = useMemo(
    () => comparisonLabels(compareTargets),
    [compareTargets],
  )
  const colorFor = (id: string) => recordColorMap[id] ?? SERIES_COLORS[0]
  const comparisonChartRows = useMemo(
    () => comparing ? metricChartRows(details, metricKey) : [],
    [details, metricKey, comparing],
  )
  const rows = comparing ? comparisonChartRows : analysis.chartRows
  const differences = useMemo(
    () => metricComparisonRows(details, metricKey),
    [details, metricKey],
  )
  const baselineIndex = Math.max(
    0,
    details.findIndex((item) => item.record.id === baselineRecordId),
  )
  const baseId = details[baselineIndex]?.record.id
  const currents = useMemo(
    () =>
      [
        ...new Set(
          details.flatMap((item) =>
            item.points
              .filter((point) => finite(point.currentA))
              .map((point) => Number(point.currentA.toFixed(6))),
          ),
        ),
      ].sort((a, b) => a - b),
    [details],
  )
  const activeCurrent =
    compareCurrent != null && currents.includes(compareCurrent)
      ? compareCurrent
      : currents[0]
  const currentComparison = differences.find(
    (row) => row.currentA === activeCurrent,
  )
  const lines: ReportLine[] = details.map((item, index) => ({
    key: `series${index}`,
    label: comparing
      ? (labels.get(item.record.id) ?? recordLabel(item.record))
      : metric.label,
    color: comparing ? colorFor(item.record.id) : "var(--app-accent)",
    showPoints: true,
    lineWidth: comparing ? 2 : 3,
  }))
  if (!comparing && analysis.result?.fit) lines.push({ key: "fit", label: "线性拟合（计算）", color: "var(--muted-foreground)", dash: [6, 4], lineWidth: 1.5 })
  const annotatedPoint = comparing
    ? measuredCurrentMatch(
        details[baselineIndex]?.points ?? [],
        activeCurrent ?? NaN,
      ).item
    : currentPoint
  const annotations =
    annotatedPoint && finite(annotatedPoint[metricKey])
      ? [
          {
            x: annotatedPoint.currentA,
            y: annotatedPoint[metricKey],
            label: `${comparing ? "当前电流 " : ""}${numberText(annotatedPoint.currentA, 2)} A`,
            color: comparing && baseId ? colorFor(baseId) : "var(--app-accent)",
          },
        ]
      : []
  const singleSpectra = useMemo(
    () =>
      spectrumDetails.find((item) => item.record.id === currentRecord?.id)
        ?.spectra ?? [],
    [spectrumDetails, currentRecord?.id],
  )
  const selectedSpectrumIndices = useMemo(
    () =>
      currentRecord
        ? (spectrumChoices[currentRecord.id] ??
          singleSpectra.map((_, index) => index))
        : [],
    [currentRecord, spectrumChoices, singleSpectra],
  )
  const spectrumMatches = useMemo(
    () =>
      details.map((item) => {
        const spectra =
          spectrumDetails.find((loaded) => loaded.record.id === item.record.id)
            ?.spectra ?? []
        return measuredCurrentMatch(spectra, activeCurrent ?? NaN)
      }),
    [details, spectrumDetails, activeCurrent],
  )
  const singleMatch = useMemo(
    () => measuredCurrentMatch(singleSpectra, currentPoint?.currentA ?? NaN),
    [singleSpectra, currentPoint?.currentA],
  )
  const displayedSpectra = useMemo<(SpectrumSeries | null)[]>(
    () =>
      comparing
        ? spectrumMatches.map((match) => match.item)
        : curveView === "multiSpectrum"
          && tab !== "report" ? selectedSpectrumIndices.flatMap((index) =>
              singleSpectra[index] ? [singleSpectra[index]] : [],
            )
          : [singleMatch.item],
    [
      comparing,
      spectrumMatches,
      curveView,
      selectedSpectrumIndices,
      tab,
      singleSpectra,
      singleMatch.item,
    ],
  )
  const spectralRows = useMemo(
    () => spectrumChartRows(displayedSpectra),
    [displayedSpectra],
  )
  const spectrumLines: ReportLine[] = displayedSpectra.map(
    (spectrum, index) => ({
      key: `series${index}`,
      label: comparing
        ? (labels.get(details[index]?.record.id) ?? "记录")
        : `${numberText(spectrum?.currentA, 3)} A`,
      color: comparing
        ? colorFor(details[index]?.record.id)
        : spectrumColor(curveView === "multiSpectrum" ? selectedSpectrumIndices[index] : index),
      lineWidth: displayedSpectra.length === 1 ? 2.3 : 1.6,
    }),
  )
  const testModes = [
    ...new Set([
      "automatic",
      "manual",
      ...(listing?.records.map((record) => record.testMode).filter(Boolean) ??
        []),
      ...(testMode && testMode !== "unrecorded" ? [testMode] : []),
    ]),
  ]
  const pointColumns = DATA_METRICS.filter((item) =>
    detail?.points.some((point) => finite(point[item.key])),
  )
  const maximum = detail
    ? extractSummaryMetrics(detail.points).maxPowerPoint
    : null
  const warnings = details.flatMap((item) =>
    item.warnings.map(
      (warning) =>
        `${comparing ? `${labels.get(item.record.id)}：` : ""}${warning}`,
    ),
  )
  const tabs = comparing ? [
    ["metrics", "曲线叠加", ChartSpline],
    ["spectrum", "同电流光谱", Waves],
    ["points", "数值对照", Table2],
    ["info", "记录信息", FileText],
  ] as const : [
    ["report", "报告概览", FileChartColumn],
    ["metrics", "指标曲线", ChartSpline],
    ["spectrum", "光谱分析", Waves],
    ["points", "数据与信息", Table2],
  ] as const
  const activeTab = tab === "curves" ? (curveView === "metrics" ? "metrics" : "spectrum") : tab
  const singlePointView = !comparing && (curveView === "metrics" || curveView === "spectrum")
  const deltaUnit = metric.unit === "%" ? "百分点" : metric.unit
  function matchStatus(
    index: number,
    currentA: number,
    value: number | null,
    ambiguous: boolean,
  ) {
    if (ambiguous) return "重复电流点"
    if (!finite(value)) return "缺测"
    return measuredCurrentMatch(details[index].points, currentA).status
  }
  function deltaText(value: number | null, base: number | null) {
    if (!finite(value) || !finite(base)) return "Δ 不可计算"
    const delta = value - base
    return `Δ ${signed(delta)} ${deltaUnit} · ${base === 0 ? "基准为 0，相对差不可计算" : `${signed((delta / base) * 100)}%`}`
  }

  return (
    <section className="data-browser" aria-label="数据浏览">
      {visible && toolbarHost && createPortal(
        <div className="data-browser db-command">
          <div className="db-filter-row">
            <h1 data-tauri-drag-region>{reading ? comparing ? "记录对比" : "测试报告" : "数据浏览"}</h1>
            {reading && <Button variant="outline" onClick={returnToSearch}><ArrowLeft size={16}/>返回查询</Button>}
            <div className="archive-spacer" data-tauri-drag-region />
            <Button
              variant="outline"
              size="sm"
              title="刷新" aria-label="刷新"
              disabled={!enabled} aria-disabled={!enabled || listBusy || importBusy}
              onClick={() => { if (!listBusy && !importLock.current) setRefresh((value) => value + 1) }}
            >
              <RefreshCw size={15} className={listBusy ? "animate-spin" : ""} />
            </Button>
            {!reading && (
              <div className="db-source-anchor" ref={sourceAnchor}>
                <Button variant="outline" size="sm" aria-expanded={sourceOpen}
                  aria-controls="db-source-options" title="切换数据源"
                  onClick={() => setSourceOpen(value => !value)}>
                  {source === "database" ? <><Database size={16} />测试数据库</> : <><FolderOpen size={16} />Excel 文件</>}
                  <ChevronDown size={14} />
                </Button>
                {sourceOpen && (
                  <div {...busyInteraction(() => importLock.current)} aria-busy={importBusy} id="db-source-options" className="db-source-options">
                    <div className="db-filter-row">
                      <div
                        className="db-view-switch"
                        role="group"
                        aria-label="数据来源"
                      >
                        <button
                          aria-pressed={source === "database"}
                          disabled={!enabled}
                          onClick={() => changeSource("database")}
                        >
                          <Database size={15} />
                          测试数据库
                        </button>
                        <button
                          aria-pressed={source === "excel"}
                          disabled={!enabled}
                          onClick={() => changeSource("excel")}
                        >
                          <FolderOpen size={15} />
                          Excel 文件
                        </button>
                      </div>
                    </div>
                    {source === "excel" && (
                      <form
                        className="db-directory"
                        onSubmit={(event) => {
                          event.preventDefault()
                          applyDirectory(directoryDraft)
                        }}
                      >
                        <input
                          aria-label="数据目录"
                          value={directoryDraft}
                          disabled={!enabled}
                          onChange={(event) => setDirectoryDraft(event.target.value)}
                          placeholder="测试 Excel 所在目录"
                        />
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={!enabled}
                          onClick={() => void chooseDirectory()}
                        >
                          选择目录
                        </Button>
                        <Button
                          type="submit"
                          variant="outline"
                          size="sm"
                          disabled={!enabled} aria-disabled={!enabled || listBusy || importBusy}
                        >
                          读取目录
                        </Button>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          className="w-36 shrink-0" aria-busy={importBusy}
                          disabled={!enabled || !root} aria-disabled={importBusy || listBusy || !enabled || !root}
                          onClick={() => void importRecords()}
                        >
                          {importBusy ? "正在导入…" : "导入已完成测试"}
                        </Button>
                      </form>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>, toolbarHost)}
      {!enabled && (
        <div className="db-notice">{disabledReason || "数据浏览已锁定"}</div>
      )}
      {listError && (
        <div className="db-notice is-error" role="alert">
          {listError}
        </div>
      )}
      {notice && (
        <div className="db-notice db-notice-row" role="status">
          <span>{notice}</span>
          <button
            aria-label="关闭提示"
            onClick={() => {
              setNotice("")
              setImportWarnings([])
            }}
          >
            <X size={16} />
          </button>
          {!!importWarnings.length && (
            <details>
              <summary>导入详情（{importWarnings.length}）</summary>
              <ul>
                {importWarnings.map((warning, index) => (
                  <li key={index}>{warning}</li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
      <div
        className="db-workspace"
        data-comparing={comparing}
      >
        <section className="db-list-panel" aria-label="测试记录列表" hidden={reading}>
          <div className="archive-hero">
            <SearchArtwork />
            <h2>查找测试报告</h2>
            <form className="archive-search" onSubmit={event => {
              event.preventDefault()
              if (!enabled || !sn.trim() || importLock.current) return
              listGuard.current.invalidate()
              setLookupNote("")
              openExact.current = true
              setPage(1)
              setSn(sn.trim())
              setSubmission(value => value + 1)
            }}>
              <ScanLine size={24} />
              <input ref={searchBox} aria-label="搜索 SN" autoComplete="off" value={sn} disabled={!enabled}
                onChange={event => filter(() => setSn(event.target.value))}
                placeholder="输入或扫描产品 SN" />
              {sn && <button type="button" aria-label="清除 SN" onClick={() => {
                filter(() => setSn(""))
                searchBox.current?.focus()
              }}><X size={18} /></button>}
              <button type="submit" disabled={!enabled || !sn.trim() || (source === "excel" && !root)}>查询报告 <ArrowRight size={17}/></button>
            </form>
            {lookupNote && <p role="status">{lookupNote}</p>}
          </div>
          <div className="archive-results">
            <div className="archive-tools">
              <h3>{sn || station || status || testMode || dateMode !== "all" ? "查询结果" : "最近测试"}</h3>
              <span role="status">{listBusy ? "查询中…" : `${listing?.total ?? 0} 条`}</span>
              <div className="archive-spacer" />
              {(sn || station || status || testMode || dateMode !== "all") && (
                <button className="archive-reset" onClick={() => filter(() => {
                  setSn(""); setStation(""); setStatus(""); setTestMode(""); setDateMode("all"); setFrom(""); setTo("")
                })}>清除筛选</button>
              )}
              <div className="archive-filters">
                <label>
                  <NativeSelect
                    aria-label="日期范围"
                    value={dateMode}
                    disabled={!enabled}
                    onChange={(value) =>
                      filter(() => setDateMode(value))
                    }
                  >
                    <option value="all">全部时间</option>
                    <option value="today">今天</option>
                    <option value="week">最近 7 天</option>
                    <option value="custom">自定义</option>
                  </NativeSelect>
                </label>
                <label>
                  <NativeSelect
                    aria-label="测试类型筛选"
                    value={testMode}
                    disabled={!enabled}
                    onChange={(value) =>
                      filter(() => setTestMode(value))
                    }
                  >
                    <option value="">全部类型</option>
                    {testModes.map((mode) => (
                      <option key={mode} value={mode}>
                        {modeText(mode)}
                      </option>
                    ))}
                    <option value="unrecorded">未记录</option>
                  </NativeSelect>
                </label>
                <label>
                  <NativeSelect
                    aria-label="测试站别筛选"
                    value={station}
                    disabled={!enabled}
                    onChange={(value) =>
                      filter(() => setStation(value))
                    }
                  >
                    <option value="">全部站别</option>
                    {listing?.stations.map((item) => (
                      <option key={item}>{item}</option>
                    ))}
                  </NativeSelect>
                </label>
                {source === "excel" && (
                  <label>
                    <NativeSelect
                      aria-label="记录状态筛选"
                      value={status}
                      disabled={!enabled}
                      onChange={(value) =>
                        filter(() => setStatus(value))
                      }
                    >
                      <option value="">全部状态</option>
                      {listing?.statuses.map((item) => (
                        <option key={item} value={item}>
                          {flowLabel(item)}
                        </option>
                      ))}
                      <option value="read_error">读取失败</option>
                    </NativeSelect>
                  </label>
                )}
              </div>
            </div>
            {dateMode === "custom" && (
              <div className="db-date-range">
                <label>
                  开始日期
                  <input
                    aria-label="开始日期"
                    type="date"
                    value={from}
                    disabled={!enabled}
                    onChange={(event) => filter(() => setFrom(event.target.value))}
                  />
                </label>
                <label>
                  结束日期
                  <input
                    aria-label="结束日期"
                    type="date"
                    value={to}
                    disabled={!enabled}
                    onChange={(event) => filter(() => setTo(event.target.value))}
                  />
                </label>
              </div>
            )}
            <div className="db-diagnostic-area">
              {!!listing?.warnings.length && (
                <details className="db-diagnostics">
                  <summary>扫描诊断（{listing.warnings.length}）</summary>
                  <ul>
                    {listing.warnings.map((warning, index) => (
                      <li key={index}>{warning}</li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
            {!!listing?.errorCount && <span className="db-error-count">{listing.errorCount} 条异常</span>}
            <div className="db-records" ref={recordsScroll} aria-busy={listBusy}>
              <div className="archive-columns" aria-hidden="true">
                <span>对比</span><span>产品 SN</span><span>测试时间</span><span>测试站</span><span>温度</span>
                <span>测试类型</span><span>最大功率</span><span />
              </div>
              {!listing?.records.length ? (
                <div className="db-empty">
                  <Database size={26} />
                  <p>{listBusy ? "正在读取测试记录…" : source === "excel" && !root ? "请选择 Excel 目录" : "未找到测试记录"}</p>
                </div>
              ) : (
                listing.records.map(record => (
                    <RecordRow key={recordKey(record)}
                      record={record}
                      checked={compareRecordIds.includes(record.id)}
                      limit={compareRecordIds.length >= MAX_COMPARISONS}
                      active={visible && enabled && !reading && !listBusy}
                      load={loadDetail}
                      onView={viewRecord}
                      onToggle={toggleCompare}
                    />
                ))
              )}
            </div>
            {!!compareRecordIds.length && (
              <div className="db-basket" aria-label="比较篮">
                <details>
                  <summary>
                    <strong>已选 {compareRecordIds.length} / {MAX_COMPARISONS}</strong>查看已选记录
                  </summary>
                  <div className="db-basket-records">
                    {compareTargets.map((record) => (
                      <div key={record.id}>
                        <i style={{ background: colorFor(record.id) }} />
                        <span title={recordLabel(record)}>
                          {labels.get(record.id)}
                        </span>
                        <button
                          aria-label={`移除 ${recordLabel(record)}`}
                          onClick={() => toggleCompare(record)}
                        >
                          <X size={14} />
                        </button>
                      </div>
                    ))}
                  </div>
                </details>
                <div className="db-basket-actions">
                  <Button size="sm" variant="ghost" onClick={clearCompare}>
                    清空
                  </Button>
                  <Button
                    size="sm"
                    disabled={comparing || compareRecordIds.length < 2 || !enabled}
                    onClick={() => {
                      setComparing(true)
                      setTab("curves")
                      setCurveView("metrics")
                    }}
                  >
                    <ArrowLeftRight size={14} />
                    {comparing ? `比较中 ${compareRecordIds.length} 条` : compareRecordIds.length === 1 ? "再选一条" : "开始比较"}
                  </Button>
                </div>
              </div>
            )}
            <footer className="db-pagination">
              <span>
                第 {listing?.page ?? 1} / {listing?.pageCount ?? 1} 页
              </span>
              <div>
                <Button
                  aria-label="上一页"
                  variant="ghost"
                  size="sm"
                  disabled={!enabled || page <= 1} aria-disabled={listBusy || !enabled || page <= 1}
                  onClick={() => { if (!listBusy) setPage((value) => value - 1) }}
                >
                  <ChevronLeft size={16} />
                </Button>
                <Button
                  aria-label="下一页"
                  variant="ghost"
                  size="sm"
                  disabled={
                    !enabled || page >= (listing?.pageCount ?? 1)
                  }
                  aria-disabled={listBusy || !enabled || page >= (listing?.pageCount ?? 1)} onClick={() => { if (!listBusy) setPage((value) => value + 1) }}
                >
                  <ChevronRight size={16} />
                </Button>
              </div>
            </footer>
          </div>
        </section>
        <article hidden={!reading} className="db-detail-panel" aria-label="测试详情">
          <div className="db-panel-heading">
            <div className="db-record-heading">
              <h2 title={!comparing && !historyMode ? currentRecord?.sn || currentRecord?.fileName : undefined}>{historyMode ? "产品履历" : comparing ? `${compareTargets.length} 条记录对比` : currentRecord?.sn || currentRecord?.fileName || "测试详情"}</h2>
              {!comparing && !historyMode && currentRecord && (
                <div className="db-identity">
                  <time>{timeText(currentRecord.timeMs)}{currentRecord.timeSource === "modified" && "（文件修改时间）"}</time>
                  <span>{currentRecord.station || "站别未记录"}</span>
                  <span>{currentRecord.temperature || "温度未记录"}</span>
                  <span>{modeText(currentRecord.testMode)}</span>
                  <span>{currentRange(currentRecord)}</span>
                  <span>{currentRecord.pointCount} 点</span>
                </div>
              )}
            </div>
            {!historyMode && <div className="db-actions">
              {!comparing && currentRecord && history.records.length > 1 &&
                history.records.some(record => record.id === currentRecord.id) && (
                  <NativeSelect aria-label="切换同 SN 报告" value={currentRecord.id} onChange={id => {
                    const target = history.records.find(record => record.id === id)
                    if (target && target.id !== currentRecord.id) viewRecord(target)
                  }}>
                    {[...history.records].reverse().map(record => (
                      <option key={record.id} value={record.id}>{timeText(record.timeMs)} · {record.station || modeText(record.testMode)}</option>
                    ))}
                  </NativeSelect>
                )}
              {!comparing && history.records.length > 1 && <Button size="sm" variant="ghost"
                onClick={() => setHistorySn(currentRecord!.sn)}><History size={16} />履历 · {history.records.length} 次测试</Button>}
              {!comparing && !history.records.length && history.busy && <span role="status">履历查询中…</span>}
              {comparing ? (
                reportOpen && <Button size="sm" variant="ghost" onClick={() => {
                  setComparing(false)
                  setTab("report")
                  setCurveView("metrics")
                }}><ArrowLeft size={15} />返回当前报告</Button>
              ) : (
                currentRecord && (
                  <Button
                    size="sm"
                    variant="ghost"
                    title={
                      compareRecordIds.length >= MAX_COMPARISONS &&
                      !compareRecordIds.includes(currentRecord.id)
                        ? "最多比较 5 条记录"
                        : "加入比较篮"
                    }
                    disabled={
                      !enabled ||
                      !currentRecord.pointCount ||
                      currentRecord.readStatus === "error" ||
                      (compareRecordIds.length >= MAX_COMPARISONS &&
                        !compareRecordIds.includes(currentRecord.id))
                    }
                    onClick={() => toggleCompare(currentRecord)}
                  >
                    <ArrowLeftRight size={16} />{compareRecordIds.includes(currentRecord.id)
                      ? "移出对比"
                      : "加入对比"}
                  </Button>
                )
              )}
              {!comparing && compareRecordIds.length >= 2 && (
                <Button size="sm" disabled={!enabled} onClick={() => {
                  setComparing(true)
                  setTab("curves")
                  setCurveView("metrics")
                }}>开始比较</Button>
              )}
              {!comparing && currentRecord && (
                <details
                  className="db-more"
                  onKeyDown={(event) => {
                    if (event.key === "Escape") event.currentTarget.open = false
                  }}
                >
                  <summary aria-label="更多" title="更多"><Ellipsis size={18} /></summary>
                  <div>
                    <button
                      disabled={!currentRecord.sourcePath} aria-disabled={fileBusy || !currentRecord.sourcePath}
                      onClick={(event) => {
                        event.currentTarget
                          .closest("details")
                          ?.removeAttribute("open")
                        void fileAction(currentRecord, false)
                      }}
                    >
                      打开原始 Excel
                    </button>
                    <button
                      disabled={!currentRecord.sourcePath} aria-disabled={fileBusy || !currentRecord.sourcePath}
                      onClick={(event) => {
                        event.currentTarget
                          .closest("details")
                          ?.removeAttribute("open")
                        void fileAction(currentRecord, true)
                      }}
                    >
                      在文件夹中显示
                    </button>
                  </div>
                </details>
              )}
            </div>}
          </div>
          {!historyMode && <div className="db-viewbar">
            <div className="db-segmented-tabs" role="tablist" aria-label="详情视图">
              {tabs.map(([id, label, Icon]) => (
                <button key={id} role="tab" aria-selected={activeTab === id}
                  aria-controls="db-analysis-panel" onClick={() => {
                    if (id === "report" || id === "points" || id === "info") setTab(id)
                    else if (activeTab !== id) { setTab("curves"); setCurveView(id) }
                  }}>
                  <Icon size={16} />{label}
                </button>
              ))}
            </div>
          </div>}
          <div
            id="db-analysis-panel"
            role={historyMode ? "region" : "tabpanel"}
            aria-label={historyMode ? "产品履历" : tabs.find(([id]) => id === activeTab)?.[1]}
            className="db-detail-scroll" data-report={tab === "report" && !historyMode}
            ref={detailScroll}
            aria-busy={busy}
          >
            {historyMode ? (
              !visible || !enabled ? <div className="db-empty">数据浏览当前不可用</div> : history.busy && !history.records.length ? <div className="db-empty">正在查询同 SN 测试摘要…</div> : history.error ? <div role="alert" className="db-notice">{history.error}</div> :
              <ProductHistory key={historySn} records={history.records} load={loadDetail}
                onBack={() => setHistorySn(null)} onView={viewRecord} chosen={compareRecordIds} onToggle={toggleCompare}
                onCompare={() => { setHistorySn(null); setComparing(true); setTab("curves"); setCurveView("metrics") }} />
            ) : busy ? (
              <div className="db-empty">正在读取测试数据…</div>
            ) : error ? (
              <div className="db-notice is-error" role="alert">
                {error}
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => { if (!listBusy && !importLock.current) setRefresh((value) => value + 1) }}
                >
                  重试
                </Button>
              </div>
            ) : !details.length ? (
              <div className="db-empty">
                <BarChart3 size={28} />
                <p>暂无测试数据</p>
              </div>
            ) : (
              <>
                {!comparing && history.error && <p role="status">履历读取失败：{history.error}</p>}
                {comparing && (
                  <div className="db-comparison-heading">
                    {(tab === "points" || (tab === "curves" && curveView === "metrics")) && (
                      <label>
                        指标
                        <NativeSelect
                          aria-label="分析指标"
                          value={metricKey}
                          disabled={!availableMetrics.length}
                          onChange={(value) =>
                            changeMetric(value as DataMetricKey)
                          }
                        >
                          {!availableMetrics.length && (
                            <option value="powerW">无可用指标</option>
                          )}
                          {availableMetrics.map((item) => (
                            <option key={item.key} value={item.key}>
                              {item.label} ({item.unit})
                            </option>
                          ))}
                        </NativeSelect>
                      </label>
                    )}
                    <label>
                      基准记录
                      <NativeSelect
                        aria-label="基准记录"
                        value={baseId ?? ""}
                        onChange={(value) =>
                          setBaselineRecordId(value)
                        }
                      >
                        {details.map((item) => (
                          <option key={item.record.id} value={item.record.id}>
                            {labels.get(item.record.id)}
                          </option>
                        ))}
                      </NativeSelect>
                    </label>
                  </div>
                )}
                {comparing && (
                  <div className="db-chart-legend" aria-label="比较记录图例">
                    {details.map((item) => (
                      <span
                        key={item.record.id}
                        data-record-id={item.record.id}
                        title={recordLabel(item.record)}
                      >
                        <i style={{ background: colorFor(item.record.id) }} />
                        {labels.get(item.record.id)}
                        {item.record.id === baseId && <b>基准</b>}
                      </span>
                    ))}
                  </div>
                )}
                {comparing &&
                  new Set(
                    details.map((item) => item.record.temperature || "未记录"),
                  ).size > 1 && (
                    <p className="db-comparison-warning" role="status"><TriangleAlert size={16} />测试温度不同</p>
                  )}
                {comparing &&
                  details.some(
                    (item) => item.record.flowStatus !== "completed",
                  ) && (
                    <p className="db-comparison-warning" role="status"><TriangleAlert size={16} />部分测试未完成或状态未知，测点可能不完整</p>
                  )}
                {tab === "curves" && (
                  <>
                    {!comparing && activeTab === "spectrum" && (
                      <div className="db-view-switch" role="group" aria-label="光谱分析模式">
                        {([["spectrum", "单点光谱", Waves], ["multiSpectrum", "多电流叠加", Layers],
                          ["evolution", "光谱演变", BarChart3]] as const).map(([mode, label, Icon]) => (
                          <button key={mode} aria-pressed={curveView === mode} onClick={() => setCurveView(mode)}>
                            <Icon size={15} />{label}
                          </button>
                        ))}
                      </div>
                    )}
                    {!comparing && detail && curveView === "metrics" && (
                      <>
                        <label className="db-thermal-trigger">
                          <input type="checkbox" checked={thermalEnabled}
                            onChange={event => setThermalEnabled(event.target.checked)} />
                          热阻与结温
                        </label>
                        <ThermalAnalysis key={detail.record.id + ":" + detail.record.version} detail={detail} enabled={thermalEnabled} />
                      </>
                    )}
                    <div className="db-inspector" data-side={singlePointView && !!currentPoint}>
                      {singlePointView && currentPoint && (
                        <div
                          className="db-current-point"
                          aria-label="当前测试点读数"
                        >
                          <div className="db-current-label">
                            <strong>测试点</strong>
                            <span>
                              {curveView === "metrics" ? `测点 ${validPoints.indexOf(currentPoint) + 1} / ${validPoints.length}` : `${numberText(currentPoint.currentA)} A`}
                            </span>
                            <button onClick={() => setTab("points")}>
                              查看表格
                            </button>
                          </div>
                          <div className="db-channels" role="group" aria-label="分析指标">
                            {availableMetrics.map(item => (
                              <button key={item.key} title={`查看${item.label}随电流变化的曲线`} aria-pressed={curveView === "metrics" && metricKey === item.key}
                                onClick={() => { changeMetric(item.key); setCurveView("metrics") }}>
                                <span>{item.label}</span>
                                <strong>{numberText(currentPoint[item.key])} <small>{item.unit}</small></strong>
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                      {curveView === "metrics" ? (
                        <div className="db-chart-section">
                          <div className="db-chart-title">
                            {!comparing && currentPoint ? (
                              <div className="db-reading">
                                <span>{metric.label}</span>
                                <strong>{numberText(currentPoint[metricKey])}</strong>
                                <small>{metric.unit}</small>
                                <span>电流 {numberText(currentPoint.currentA)} A</span>
                              </div>
                            ) : <strong>{metric.label}—电流{comparing ? "叠加" : "曲线"}</strong>}
                            {!comparing && analysis.result?.fit && <span className="db-fit-legend">线性拟合</span>}
                          </div>
                          <div className="db-chart">
                            {rows.length ? (
                              <ReportChart
                                data={rows}
                                xKey="currentA"
                                lines={lines}
                                power={metricKey === "powerW"}
                                ariaLabel={`${comparing ? "多记录" : "单记录"}${metric.label}电流曲线`}
                                yLabel={`${metric.label} (${metric.unit})`}
                                annotations={annotations}
                                selectedPoints={!comparing ? analysis.selectedPoints : undefined}
                                onPointSelect={comparing ? undefined : (rowIndex) => {
                                  const row = analysis.chartRows[rowIndex]
                                  if (!row) return
                                  if (analysis.state.enabled) analysis.selectChartPoint(row.rowId)
                                  else selectPoint(row.rowId)
                                }}
                              />
                            ) : (
                              <div className="db-empty">
                                未记录有效的{metric.label}数据
                              </div>
                            )}
                            {!!rows.length && (
                              <span className="db-axis-label">电流 (A)</span>
                            )}
                          </div>
                        </div>
                      ) : (
                        <div
                          className="db-spectrum-section"
                          aria-busy={spectraBusy}
                        >
                          {spectraError && (
                            <div className="db-notice is-error">
                              光谱读取失败：{spectraError}
                              <Button
                                size="sm"
                                variant="ghost"
                                onClick={() =>
                                  setSpectraRetry((value) => value + 1)
                                }
                              >
                                重试光谱
                              </Button>
                            </div>
                          )}
                          {spectraBusy ? (
                            <div className="db-chart db-empty">正在读取光谱…</div>
                          ) : curveView === "evolution" && !comparing ? (
                            <SpectralWaterfallChart
                              spectra={singleSpectra}
                              sn={detail?.record.sn}
                            />
                          ) : (
                            <>
                              {curveView === "multiSpectrum" && !comparing && currentRecord && (
                                <SpectrumPicker spectra={singleSpectra} selected={selectedSpectrumIndices}
                                  onChange={indices => setSpectrumChoices(previous => ({
                                    ...previous, [currentRecord.id]: indices,
                                  }))}
                                />
                              )}
                              <div className="db-chart-title">
                                <strong>
                                  {comparing
                                    ? "同电流光谱叠加"
                                    : curveView === "multiSpectrum"
                                      ? "多电流光谱叠加"
                                      : "当前测试点光谱"}
                                </strong>
                                <span>
                                  {comparing
                                    ? `${numberText(activeCurrent, 3)} A`
                                    : curveView === "spectrum"
                                      ? `${numberText(currentPoint?.currentA)} A · ${singleMatch.status}`
                                      : `${displayedSpectra.length} 条光谱`}
                                </span>
                              </div>
                              <div className="db-chart">
                                {spectralRows.length ? (
                                  <ReportChart
                                    data={spectralRows}
                                    xKey="wavelengthNm"
                                    lines={spectrumLines}
                                    spectrumPoint={!comparing && curveView === "spectrum" ? currentPoint : undefined}
                                    ariaLabel="原始强度光谱叠加"
                                    yLabel="原始强度 (响应值)"
                                  />
                                ) : (
                                  <div className="db-empty">
                                    {curveView === "multiSpectrum" &&
                                    singleSpectra.length
                                      ? "请选择要叠加的电流"
                                      : `此电流无可用光谱${singleMatch.status === "重复电流点" && !comparing ? "：重复电流点，请使用多电流光谱逐条核对" : ""}`}
                                  </div>
                                )}
                                {!!spectralRows.length && (
                                  <span className="db-axis-label">波长 (nm)</span>
                                )}
                              </div>
                            </>
                          )}
                        </div>
                      )}
                    </div>
                    {(comparing || singlePointView) && <PointNavigator
                      comparing={comparing}
                      onPeak={!comparing && maximum && finite(maximum.currentA) ? () => {
                        selectPoint(maximum.rowId)
                        setCurveView("metrics")
                        changeMetric("powerW")
                      } : undefined}
                      values={
                        comparing
                          ? currents
                          : validPoints.map((point) => point.currentA)
                      }
                      index={
                        comparing
                          ? Math.max(0, currents.indexOf(activeCurrent))
                          : currentPoint
                            ? validPoints.indexOf(currentPoint)
                            : 0
                      }
                      onChange={(index) =>
                        comparing
                          ? setCompareCurrent(currents[index])
                          : selectPoint(validPoints[index].rowId)
                      }
                    />}
                    {!comparing && detail && curveView === "metrics" && <Characterization detail={detail} metricKey={metricKey} analysis={analysis} />}
                    {comparing && (
                      <div className="db-current-comparison">
                        <div className="db-table-scroll">
                          <table className="db-data-table db-current-table">
                            <thead>
                              <tr>
                                <th>
                                  记录 · 当前 {numberText(activeCurrent, 3)} A
                                </th>
                                <th>
                                  {curveView === "metrics"
                                    ? `${metric.label} (${metric.unit})`
                                    : "光谱"}
                                </th>
                                <th>
                                  {curveView === "metrics"
                                    ? "相对基准"
                                    : "实测电流 (A)"}
                                </th>
                                <th>匹配状态</th>
                              </tr>
                            </thead>
                            <tbody>
                              {details.map((item, index) => {
                                const value =
                                  currentComparison?.values[index] ?? null
                                const base =
                                  currentComparison?.values[baselineIndex] ??
                                  null
                                const match = spectrumMatches[index]
                                return (
                                  <tr key={item.record.id}>
                                    <td title={labels.get(item.record.id)}>
                                      {labels.get(item.record.id)}
                                    </td>
                                    <td>
                                      {curveView === "metrics"
                                        ? finite(value)
                                          ? numberText(value)
                                          : "缺测"
                                        : match.item
                                          ? `${match.item.wavelengthNm.length} 点`
                                          : "缺测"}
                                    </td>
                                    <td>
                                      {curveView === "metrics"
                                        ? index === baselineIndex
                                          ? "基准"
                                          : deltaText(value, base)
                                        : match.item
                                          ? numberText(match.item.currentA, 6)
                                          : "缺测"}
                                    </td>
                                    <td>
                                      {curveView === "metrics"
                                        ? matchStatus(
                                            index,
                                            activeCurrent ?? NaN,
                                            value,
                                            currentComparison?.ambiguous[
                                              index
                                            ] ?? false,
                                          )
                                        : spectraBusy
                                          ? "读取中…"
                                          : match.status}
                                    </td>
                                  </tr>
                                )
                              })}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    )}
                  </>
                )}
                {tab === "report" && detail && (
                  <>
                    <div className="report-controls">
                      <h3>{currentPoint && currentPoint === peakPoint ? "最大功率点" : "实测点"}</h3>
                      <NativeSelect aria-label="报告测点" value={String(currentPoint?.rowId ?? "")} disabled={!validPoints.length}
                        onChange={id => selectPoint(Number(id))}>
                        {validPoints.map((point, index) => <option key={point.rowId} value={point.rowId}>
                          #{index + 1} · {numberText(point.currentA)} A
                        </option>)}
                      </NativeSelect>
                      {peakPoint && currentPoint !== peakPoint && <button onClick={() => selectPoint(peakPoint.rowId)}>定位最大功率</button>}
                      <button onClick={() => setTab("points")}>查看表格</button>
                      <span>{flowLabel(detail.record.flowStatus)}</span>
                    </div>
                    <TestReport points={validPoints} point={currentPoint} spectra={spectralRows} spectrumStatus={singleMatch.status}
                      pending={spectraBusy} error={spectraError} retry={() => setSpectraRetry(value => value + 1)}
                      inspect={view => { setSingleMetric("powerW"); setCurveView(view); setTab("curves") }} select={selectPoint} />
                  </>
                )}
                {tab === "points" &&
                  (comparing ? (
                    <div className="db-table-section">
                      <div className="db-chart-title">
                        <strong>{metric.label}逐点数值对照</strong>
                        <span>Δ ({deltaUnit})</span>
                      </div>
                      <div className="db-table-scroll">
                        <table className="db-data-table db-comparison-table">
                          <thead>
                            <tr>
                              <th>电流 (A)</th>
                              {details.map((item) => (
                                <th key={item.record.id}>
                                  {labels.get(item.record.id)}
                                  {item.record.id === baseId ? " · 基准" : ""} ({metric.unit})
                                </th>
                              ))}
                            </tr>
                          </thead>
                          <tbody>
                            {differences.map((row) => (
                              <tr
                                key={row.currentA}
                                data-selected={row.currentA === activeCurrent}
                              >
                                <td>
                                  <button
                                    aria-label={`查看 ${numberText(row.currentA, 6)} A 对比曲线`}
                                    onClick={() => {
                                      setCompareCurrent(row.currentA)
                                      setTab("curves")
                                      setCurveView("metrics")
                                    }}
                                  >
                                    {numberText(row.currentA, 6)}
                                  </button>
                                </td>
                                {row.values.map((value, index) => (
                                  <td key={details[index].record.id}>
                                    {row.ambiguous[index] ? "重复电流点" : finite(value) ? (
                                      <>
                                        {numberText(value)}
                                        {matchStatus(index, row.currentA, value, false) === "容差匹配" && "（容差匹配）"}
                                        {index !== baselineIndex && (
                                          <div>{deltaText(value, row.values[baselineIndex])}</div>
                                        )}
                                      </>
                                    ) : "缺测"}
                                  </td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  ) : (
                    <div className="db-table-section db-point-table">
                      <div className="db-chart-title">
                        <strong>原始测试点</strong>
                        <span>
                          当前 #
                          {currentPoint
                            ? validPoints.indexOf(currentPoint) + 1
                            : "未选择"}
                        </span>
                        <button onClick={() => setTab("curves")}>
                          {curveView === "metrics" ? "指标曲线" : "光谱分析"}
                        </button>
                      </div>
                      <div className="db-table-scroll">
                        <table className="db-data-table">
                          <thead>
                            <tr>
                              <th>点序号</th>
                              <th>电流 (A)</th>
                              {pointColumns.map((item) => (
                                <th key={item.key}>
                                  {item.label} ({item.unit})
                                </th>
                              ))}
                            </tr>
                          </thead>
                          <tbody>
                            {detail?.points.map((point, index) => (
                              <tr
                                key={point.rowId}
                                data-selected={
                                  point.rowId === currentPoint?.rowId
                                }
                                onClick={() =>
                                  finite(point.currentA) &&
                                  selectPoint(point.rowId)
                                }
                              >
                                <td>
                                  <button
                                    disabled={!finite(point.currentA)}
                                    aria-label={`选择测试点 ${index + 1}`}
                                    aria-pressed={
                                      point.rowId === currentPoint?.rowId
                                    }
                                    onClick={() => selectPoint(point.rowId)}
                                  >
                                    {index + 1}
                                    {point.rowId === currentPoint?.rowId
                                      ? " · 当前"
                                      : ""}
                                  </button>
                                </td>
                                <td>
                                  {finite(point.currentA)
                                    ? numberText(point.currentA)
                                    : "缺测"}
                                </td>
                                {pointColumns.map((item) => (
                                  <td key={item.key}>
                                    {finite(point[item.key])
                                      ? numberText(point[item.key])
                                      : "缺测"}
                                  </td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  ))}
                {tab === "info" && comparing && <TestConditionDiff details={details} baselineRecordId={baseId ?? null} />}
                {(tab === "info" || (!comparing && tab === "points")) &&
                  details.map((item) => (
                    <section className="db-info-section" key={item.record.id}>
                      <h3>
                        {comparing
                          ? labels.get(item.record.id)
                          : "记录来源与测试条件"}
                      </h3>
                      <dl className="db-info">
                        {Object.entries({
                          SN: item.record.sn,
                          测试时间: timeText(item.record.timeMs),
                          时间来源:
                            item.record.timeSource === "session"
                              ? "会话时间"
                              : "文件修改时间",
                          测试模式: modeText(item.record.testMode),
                          测试站: item.record.station,
                          工位编号: item.record.stationId,
                          温度: item.record.temperature,
                          "Session ID": item.record.sessionId,
                          数据来源:
                            item.record.storage === "database"
                              ? "测试数据库"
                              : "Excel 目录",
                          文件路径: item.record.sourcePath,
                          流程状态: `${flowLabel(item.record.flowStatus)}（不代表产品合格判定）`,
                          读取状态:
                            item.record.readStatus === "readable"
                              ? "可读取"
                              : `读取失败：${item.record.error}`,
                          文件版本: item.record.version,
                          测试点数量: String(item.record.pointCount),
                          有效点数量: String(item.record.validPointCount),
                          最小电流: finite(item.record.minimumCurrentA)
                            ? `${numberText(item.record.minimumCurrentA)} A`
                            : "未记录",
                          最大电流: finite(item.record.maximumCurrentA)
                            ? `${numberText(item.record.maximumCurrentA)} A`
                            : "未记录",
                        }).map(([key, value]) => (
                          <div className="db-info-row" key={key}>
                            <dt>{key}</dt>
                            <dd>{value || "未记录"}</dd>
                          </div>
                        ))}
                      </dl>
                      <div className="db-file-actions">
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={!item.record.sourcePath} aria-disabled={fileBusy || !item.record.sourcePath}
                          onClick={() => void fileAction(item.record, false)}
                        >
                          打开原始 Excel
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={!item.record.sourcePath} aria-disabled={fileBusy || !item.record.sourcePath}
                          onClick={() => void fileAction(item.record, true)}
                        >
                          在文件夹中显示
                        </Button>
                      </div>
                      {!!Object.keys(item.metadata).length && (
                        <details className="db-metadata">
                          <summary>
                            原始元数据与设备配置（
                            {Object.keys(item.metadata).length}）
                          </summary>
                          <dl className="db-info">
                            {Object.entries(item.metadata).map(
                              ([key, value]) => (
                                <div className="db-info-row" key={key}>
                                  <dt>{key}</dt>
                                  <dd>{value || "未记录"}</dd>
                                </div>
                              ),
                            )}
                          </dl>
                        </details>
                      )}
                      {!!item.warnings.length && (
                        <div className="db-info-warnings">
                          <strong>数据与格式警告</strong>
                          <ul>
                            {item.warnings.map((warning, index) => (
                              <li key={index}>{warning}</li>
                            ))}
                          </ul>
                        </div>
                      )}
                    </section>
                  ))}
                {comparing && tab !== "info" && !!warnings.length && (
                  <details className="db-warning-summary">
                    <summary>数据与格式警告（{warnings.length}）</summary>
                    <ul>
                      {warnings.map((warning, index) => (
                        <li key={index}>{warning}</li>
                      ))}
                    </ul>
                  </details>
                )}
              </>
            )}
          </div>
        </article>
      </div>
    </section>
  )
})
