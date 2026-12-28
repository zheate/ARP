import { createPortal } from "react-dom"
import { busyInteraction } from "@/components/busy-interaction"
import { NativeSelect } from "@/components/native-select"
import { ThermalAnalysis } from "@/components/thermal-analysis"
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react"
import {
  Search,
  SlidersHorizontal,
  TriangleAlert,
  ChevronDown,
  Layers,
  FileText,
  Table2,
  Waves,
  ChartSpline,
  BarChart3,
  ChevronLeft,
  ChevronRight,
  Database,
  FolderOpen,
  FileChartColumn,
  RefreshCw,
  X,
} from "lucide-react"
import { open as openDialog } from "@tauri-apps/plugin-dialog"
import { openPath, revealItemInDir } from "@tauri-apps/plugin-opener"
import { Button } from "@/components/ui/button"
import { ReportChart, type ReportLine } from "@/components/report-chart"
import { SpectralWaterfallChart } from "@/components/spectral-waterfall-chart"
import { Characterization, useCharacterization } from "@/components/data-browser-characterization"
import { ProductHistory, useSnHistory } from "@/components/data-browser-history"
import { TestConditionDiff } from "@/components/data-browser-conditions"
import { SpectrumCache } from "@/lib/spectrum-cache"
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
import { TestReport } from "./test-report"
import { FocusedReportPlots } from "./focused-report-chart"
import { RecordLibrary } from "./record-library"
import { ReportHeading, type ReportTool } from "./report-heading"
import { canCompare, recentTests, reportCurrents, selectionColors } from "@/lib/report-selection"
import { compactReading } from "@/lib/report-readings"
import { isModalOpen } from "./dialog-portal"
import "./data-browser.css"

const DIRECTORY_KEY = "power-test.data-browser.directory.v1"
const PAGE_SIZE = 50
const EMPTY_DETAILS: DataDetail[] = []
type CurveView = "metrics" | "spectrum" | "multiSpectrum" | "evolution"
type DetailLoader = (record: DataRecord, spectra?: boolean, current?: number) => Promise<DataDetail>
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
  return ({ automatic: "自动测试", manual: "手动测试" } as Record<string, string>)[mode] || mode || "未记录"
}
function signed(value: number | null) {
  return finite(value) ? `${value > 0 ? "+" : ""}${numberText(value)}` : "不可计算"
}

// Use the original spectrum index so hiding one trace never recolors its neighbors.
function spectrumColor(index: number) {
  return SERIES_COLORS[index] ?? `hsl(${(index * 137.508 + 25) % 360}, 65%, 48%)`
}

function SpectrumPicker({
  spectra,
  selected,
  onChange,
}: {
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
            <input
              type="checkbox"
              checked={checked.has(index)}
              style={{ accentColor: spectrumColor(index) }}
              onChange={() =>
                onChange(checked.has(index) ? selected.filter((i) => i !== index) : [...selected, index].sort((a, b) => a - b))
              }
            />
            {compactReading(currentA, 6)} A{(counts.get(currentA.toFixed(6)) ?? 0) > 1 && ` · 光谱 ${index + 1}`}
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
        <Button size="sm" variant="outline" onClick={onPeak}>
          定位最大功率
        </Button>
      ) : (
        <span>{comparing ? "比较电流" : "切换测点"}</span>
      )}
      <Button size="sm" variant="ghost" aria-label="上一个实测点" disabled={index <= 0} onClick={() => onChange(index - 1)}>
        <ChevronLeft size={15} />
      </Button>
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
            #{position + 1} · {compactReading(current, 6)} A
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
      generation: 0,
      points: new Map<string, DataDetail>(),
      spectra: new SpectrumCache(),
      pending: new Map<string, Promise<DataDetail>>(),
    }),
    [refresh],
  )
  useEffect(() => () => {
    // A slow IPC read can retain this closure beyond a refresh or page exit.
    // Release the other records now and prevent late reads from refilling it.
    cache.generation++
    cache.points.clear()
    cache.spectra.clear()
    cache.pending.clear()
  }, [cache])
  return useCallback(
    (record: DataRecord, spectra = false, current?: number) => {
      const generation = cache.generation
      const key = recordKey(record)
      const fullKey = JSON.stringify([key, "all"])
      const requestKey = JSON.stringify([key, spectra ? current?.toFixed(6) ?? "all" : "points"])
      const cached = spectra
        ? cache.spectra.get(fullKey) ?? cache.spectra.get(requestKey)
        : cache.points.get(key)
      if (cached) return Promise.resolve(cached)
      const pending = (spectra && cache.pending.get(fullKey)) || cache.pending.get(requestKey)
      if (pending) return pending
      const request = sendBackendRequest("dataBrowser.inspect", {
        ...(record.storage === "database" ? { recordId: record.id } : { path: record.sourcePath, version: record.version }),
        includeSpectra: spectra,
        ...(current != null ? { spectrumCurrent: current } : {}),
      })
        .then((detail) => {
          if (recordKey(detail.record) !== key) throw new Error("记录已更新，请刷新后重试")
          if (generation !== cache.generation) return detail
          // Keep arrays in a small separate cache; list summaries never retain spectra.
          const { spectra: _spectra, ...plain } = detail
          cache.points.set(key, plain)
          if (spectra) cache.spectra.set(requestKey, detail)
          while (cache.points.size > 120) cache.points.delete(cache.points.keys().next().value!)
          return detail
        })
        .finally(() => {
          if (generation === cache.generation) cache.pending.delete(requestKey)
        })
      cache.pending.set(requestKey, request)
      return request
    },
    [cache],
  )
}

// Key the published result to the exact ordered targets and cache generation.
// A render between selection and the next effect must never show the previous data.
function useRecordSet(targets: DataRecord[], load: DetailLoader, active: boolean, spectra = false, retry = 0, currentA?: number) {
  const request = useMemo(
    () => (active && targets.length ? { targets, load, spectra, retry, currentA } : null),
    [targets, load, active, spectra, retry, currentA],
  )
  const [result, publish] = useState<{ request: typeof request; details: DataDetail[]; error: string }>()
  useEffect(() => {
    if (!request) {
      publish(undefined)
      return
    }
    let cancelled = false
    void Promise.allSettled(request.targets.map((record) => request.load(record, request.spectra, request.currentA))).then((results) => {
      if (cancelled) return
      const details: DataDetail[] = []
      const failures: string[] = []
      results.forEach((result, i) => {
        if (result.status === "fulfilled") details.push(result.value)
        else failures.push(recordLabel(request.targets[i]) + "：" + message(result.reason))
      })
      // Keep available spectra. A missing measurement table instead blocks a
      // comparison, since the order of records and the baseline are significant.
      publish({ request, details: failures.length && !request.spectra ? EMPTY_DETAILS : details, error: failures.join("；") })
    })
    return () => {
      cancelled = true
    }
  }, [request])
  const current = request && result?.request === request ? result : undefined
  return { details: current?.details ?? EMPTY_DETAILS, busy: !!request && !current, error: current?.error ?? "" }
}

export const DataBrowserPage = memo(function DataBrowserPage({
  toolbarHost,
  demo = false,
  visible,
  defaultDirectory,
  enabled,
  disabledReason,
}: {
  toolbarHost?: HTMLDivElement | null
  demo?: boolean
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
  const [pointRows, setPointRows] = useState<Record<string, number>>({})
  const [compareTargets, setCompareTargets] = useState<DataRecord[]>([])
  const compareRecordIds = useMemo(() => compareTargets.map((r) => r.id), [compareTargets])
  const [baselineRecordId, setBaselineRecordId] = useState<string | null>(null)
  const [recordColorMap, setRecordColorMap] = useState<Record<string, string>>({})
  const [compareCurrent, setCompareCurrent] = useState<number | null>(null)
  const [comparing, setComparing] = useState(false)
  const [historySn, setHistorySn] = useState<string | null>(null)
  const historyMode = historySn !== null && historySn === currentRecord?.sn && !comparing
  const [tab, setTab] = useState<"report" | "curves" | "points" | "info">("report")
  const [curveView, setCurveView] = useState<CurveView>("metrics")
  const [thermalEnabled, setThermalEnabled] = useState(false)
  const [singleMetric, setSingleMetric] = useState<DataMetricKey>("powerW")
  const [compareMetric, setCompareMetric] = useState<DataMetricKey>("powerW")
  const [spectraRetry, setSpectraRetry] = useState(0)
  const [spectrumChoices, setSpectrumChoices] = useState<Record<string, number[]>>({})
  const [libraryOpen, setLibraryOpen] = useState(false)
  const [filtersOpen, setFiltersOpen] = useState(false)
  const [focusMode, setFocusMode] = useState(false)
  const reading = comparing || currentRecord !== null
  const sourceAnchor = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!sourceOpen) return
    if (!visible || !enabled) {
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
  }, [sourceOpen, visible, enabled])
  const searchBox = useRef<HTMLInputElement>(null)
  const [fileBusy, setFileBusy] = useState(false)
  const [importBusy, setImportBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [importWarnings, setImportWarnings] = useState<string[]>([])
  const importLock = useRef(false)
  const fileLock = useRef(false)
  const listGuard = useRef(requestGuard())
  const scanStamp = useRef("")
  const filteredIndex = useRef<{
    key: string
    result: DataList
    records: DataRecord[]
  } | null>(null)
  const detailScroll = useRef<HTMLDivElement>(null)
  const loadDetail = useDetailLoader(refresh)
  const historySnKey = comparing ? compareTargets[0]?.sn : currentRecord?.sn
  const stamp = JSON.stringify([source, root, refresh])
  const ready = visible && enabled && reading && scanStamp.current === stamp
  const history = useSnHistory(historySnKey ?? "", ready, refresh, source, root)
  const recent = useMemo(() => recentTests(history.records), [history.records])
  const demoComparisonPending = useRef(
    typeof window !== "undefined" &&
      new URLSearchParams(window.location.search).get("demo") === "1" &&
      new URLSearchParams(window.location.search).get("compare") === "1",
  )

  useEffect(() => {
    if (!root && defaultDirectory) {
      setRoot(defaultDirectory)
      setDirectoryDraft(defaultDirectory)
    }
  }, [root, defaultDirectory])
  useEffect(() => {
    if (visible) return
    // The next visit always rescans. Drop the old index and detail generation
    // now, without losing the filters, comparison targets or selected points.
    scanStamp.current = ""
    filteredIndex.current = null
    setRefresh((value) => value + 1)
  }, [visible])
  useEffect(() => {
    const guard = listGuard.current,
      ticket = guard.next()
    if (!visible || !enabled || (source === "excel" && !root)) {
      setListBusy(false)
      return
    }
    setListBusy(true)
    const timer = window.setTimeout(
      () => {
        void (async () => {
          try {
            const dates = dateBounds(dateMode, from, to)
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
                const first = await sendBackendRequest("dataBrowser.list", {
                  ...params,
                  refresh: scanStamp.current !== stamp,
                  page: 1,
                  pageSize: 200,
                })
                const records = [...first.records]
                for (let next = 2; next <= first.pageCount; next++) {
                  if (!guard.current(ticket)) return
                  const batch = await sendBackendRequest("dataBrowser.list", {
                    ...params,
                    refresh: false,
                    page: next,
                    pageSize: 200,
                  })
                  records.push(...batch.records)
                }
                index = { key: indexKey, result: first, records }
                if (guard.current(ticket)) filteredIndex.current = index
              }
              const records = index.records.filter((record) =>
                testMode === "unrecorded" ? !record.testMode : record.testMode === testMode,
              )
              const pageCount = Math.max(1, Math.ceil(records.length / PAGE_SIZE)),
                currentPage = Math.min(page, pageCount)
              result = {
                ...index.result,
                total: records.length,
                pageCount,
                page: currentPage,
                records: records.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE),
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
            setListError("")
            setListing(result)
            setPage(result.page)
            // Filtering changes the single preview only. A comparison can span pages and filters.
            setCurrentRecord((previous) => {
              const match = result.records.find((r) => r.id === previous?.id)
              if (match && previous && recordKey(previous) === recordKey(match)) return previous
              return match ?? result.records.find(canCompare) ?? result.records[0] ?? null
            })
            setCompareTargets((previous) => {
              const update = previous.map(
                (r) => result.records.find((item) => item.id === r.id && item.version !== r.version) ?? r,
              )
              return update.some((r, i) => r !== previous[i]) ? update : previous
            })
            if (demoComparisonPending.current) {
              demoComparisonPending.current = false
              const records = result.records.filter(canCompare).slice(0, MAX_COMPARISONS)
              if (records.length > 1) showSelection(records)
            }
          } catch (error) {
            if (guard.current(ticket)) {
              setListError(message(error))
              setListing(null)
              setCurrentRecord(null)
            }
          } finally {
            if (guard.current(ticket)) setListBusy(false)
          }
        })()
      },
      sn ? 150 : 0,
    )
    return () => {
      clearTimeout(timer)
      guard.invalidate()
    }
  }, [visible, enabled, source, root, sn, station, status, testMode, dateMode, from, to, page, refresh, stamp])

  const singleTargets = useMemo(() => (currentRecord ? [currentRecord] : []), [currentRecord])
  const targets = comparing ? compareTargets : singleTargets
  const { details, busy, error } = useRecordSet(targets, loadDetail, ready && !historyMode)
  const detail = comparing ? null : (details[0] ?? null)
  useEffect(() => {
    if (detailScroll.current) detailScroll.current.scrollTop = 0
    if (tab === "points" && !historyMode && !comparing) {
      detailScroll.current?.querySelector('.db-point-table tr[data-selected="true"]')?.scrollIntoView({ block: "nearest" })
    }
  }, [currentRecord?.id, comparing, tab, historyMode, curveView, busy])
  function resetSelection() {
    setLibraryOpen(true)
    setFocusMode(false)
    setSn("")
    setListError("")
    listGuard.current.invalidate()
    setListing(null)
    setCurrentRecord(null)
    setCompareTargets([])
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
    setTab("report")
    setCurveView("metrics")
    setRecordColorMap({})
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
    setSourceOpen(false)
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
      setSourceOpen(false)
      setSource("database")
      setRefresh((value) => value + 1)
      setNotice(`已导入 ${result.imported} 条 · 跳过 ${result.skipped} 条重复、未完成或无有效数据的记录`)
      setImportWarnings(result.warnings)
    } catch (error) {
      setNotice(`导入未完成：${message(error)}`)
    } finally {
      importLock.current = false
      setImportBusy(false)
    }
  }
  function showSelection(records: DataRecord[], baseline = records[0]?.id) {
    setCompareTargets(records)
    setRecordColorMap((previous) => selectionColors(previous, records))
    setBaselineRecordId(baseline ?? null)
    setComparing(records.length >= 2)
    setCompareCurrent(null)
    setHistorySn(null)
    setTab("report")
    if (records.length === 1) setCurrentRecord(records[0])
  }
  function toggleCompare(record: DataRecord) {
    if (!enabled) return
    const removing = compareRecordIds.includes(record.id)
    if (!removing && (!canCompare(record) || compareTargets.length >= MAX_COMPARISONS)) return
    const next = removing ? compareTargets.filter((r) => r.id !== record.id) : [...compareTargets, record]
    if (historyMode && next.length < 2) {
      setCompareTargets(next)
      setRecordColorMap((previous) => selectionColors(previous, next))
      setBaselineRecordId(next[0]?.id ?? null)
      return
    }
    const baseline = next.find((r) => r.id === baselineRecordId)
    showSelection(next, baseline?.id)
    if (next.length >= 2 && window.innerWidth < 1000) setLibraryOpen(false)
  }
  function viewRecord(record: DataRecord) {
    setSourceOpen(false)
    setNotice("")
    setHistorySn(null)
    setCurrentRecord(record)
    setComparing(false)
    setTab("report")
    setCurveView("metrics")
    if (window.innerWidth < 1000) setLibraryOpen(false)
  }
  function showSingle() {
    const record = comparing ? (compareTargets.find((r) => r.id === baselineRecordId) ?? compareTargets[0]) : currentRecord
    if (record) viewRecord(record)
  }
  function startComparison(all = false) {
    if (
      !all &&
      compareTargets.length >= 2 &&
      (comparing || historyMode || (currentRecord && compareRecordIds.includes(currentRecord.id)))
    ) {
      setComparing(true)
      setHistorySn(null)
      setTab("report")
    } else {
      const available = recent.filter(canCompare)
      const first = compareTargets.length === 1 ? compareTargets[0] : currentRecord
      const second =
        first && currentRecord && first.id !== currentRecord.id && canCompare(currentRecord)
          ? currentRecord
          : available.find((r) => r.id !== first?.id)
      if (all && available.length >= 2) showSelection(available.slice(0, MAX_COMPARISONS))
      else if (first && canCompare(first) && second) showSelection([first, second])
      else {
        if (first && canCompare(first)) showSelection([first])
        setLibraryOpen(true)
        return
      }
    }
    setLibraryOpen(false)
  }
  function replaceComparison(index: number, record: DataRecord) {
    const next = compareTargets.map((r, i) => (i === index ? record : r))
    const base = compareTargets[index].id === baselineRecordId ? record.id : baselineRecordId
    showSelection(next, base ?? next[0].id)
  }
  function openTool(view: ReportTool) {
    setFocusMode(false)
    setHistorySn(null)
    if (view === "history") {
      if (targets[0]) {
        viewRecord(targets[0])
        setHistorySn(targets[0].sn)
      }
    } else if (view === "report" || view === "points" || view === "info") setTab(view)
    else {
      setCurveView(view)
      setTab("curves")
    }
  }
  async function fileAction(record: DataRecord, locate: boolean) {
    if (fileLock.current || !enabled || !record.sourcePath) return
    fileLock.current = true
    setFileBusy(true)
    setNotice("")
    try {
      if (locate) {
        await revealItemInDir(record.sourcePath)
        setNotice("已在文件夹中显示原始 Excel")
      } else {
        const result = await openResultFile(record.sourcePath, openPath, revealItemInDir)
        setNotice(result.status === "revealed" ? `已定位文件：${result.openError}` : "已打开原始 Excel")
      }
    } catch (error) {
      setNotice(`原始 Excel 无法打开：${message(error)}。已存档数据仍可查看。`)
    } finally {
      fileLock.current = false
      setFileBusy(false)
    }
  }
  function filter(change: () => void) {
    listGuard.current.invalidate()
    change()
    setPage(1)
  }
  const currentKey = currentRecord ? recordKey(currentRecord) : ""
  function selectPoint(rowId: number) {
    if (currentRecord) setPointRows((previous) => ({ ...previous, [currentKey]: rowId }))
  }

  const validPoints = useMemo(
    () => detail?.points.filter((point) => finite(point.currentA)).sort((a, b) => a.currentA - b.currentA) ?? [],
    [detail],
  )
  const peakPoint = useMemo(() => extractSummaryMetrics(validPoints).maxPowerPoint, [validPoints])
  const currentPoint = validPoints.find((point) => point.rowId === pointRows[currentKey]) ?? peakPoint ?? validPoints[0]
  const availableMetrics = useMemo(
    () =>
      DATA_METRICS.filter((metric) =>
        details.some((item) => item.points.some((point) => finite(point.currentA) && finite(point[metric.key]))),
      ),
    [details],
  )
  const requestedMetric = comparing ? compareMetric : singleMetric
  const metric = availableMetrics.find((item) => item.key === requestedMetric) ?? availableMetrics[0] ?? DATA_METRICS[0]
  const metricKey = metric.key
  const analysis = useCharacterization(detail, metricKey)
  const changeMetric = (value: DataMetricKey) => (comparing ? setCompareMetric(value) : setSingleMetric(value))
  const labels = useMemo(() => comparisonLabels(compareTargets), [compareTargets])
  const colorFor = (id: string) => recordColorMap[id] ?? "var(--db-series-0)"
  const reportColors = useMemo(
    () => targets.map((r) => (comparing ? recordColorMap[r.id] : "var(--db-series-0)")),
    [targets, comparing, recordColorMap],
  )
  const reportLabels = useMemo(() => targets.map((r) => labels.get(r.id) ?? recordLabel(r)), [targets, labels])
  const comparisonChartRows = useMemo(
    () => (comparing ? metricChartRows(details, metricKey) : []),
    [details, metricKey, comparing],
  )
  const rows = comparing ? comparisonChartRows : analysis.chartRows
  const differences = useMemo(() => metricComparisonRows(details, metricKey), [details, metricKey])
  const baselineIndex = Math.max(
    0,
    details.findIndex((item) => item.record.id === baselineRecordId),
  )
  const baseId = details[baselineIndex]?.record.id
  const { currents, highestCommon } = useMemo(() => reportCurrents(details), [details])
  const activeCurrent =
    compareCurrent != null && currents.includes(compareCurrent)
      ? compareCurrent
      : (highestCommon ?? currents[currents.length - 1])
  const selectedCurrent = comparing ? activeCurrent : currentPoint?.currentA
  const allSpectra = tab === "curves" && (curveView === "multiSpectrum" || curveView === "evolution")
  const needsSpectra = ready && !historyMode && (allSpectra ||
    ((tab === "report" || (tab === "curves" && curveView === "spectrum")) && finite(selectedCurrent)))
  const {
    details: spectrumDetails,
    busy: spectraBusy,
    error: spectraError,
  } = useRecordSet(targets, loadDetail, needsSpectra, true, spectraRetry, allSpectra ? undefined : selectedCurrent ?? undefined)
  function resetCurrent() {
    if (comparing) setCompareCurrent(null)
    else if (peakPoint) selectPoint(peakPoint.rowId)
  }
  function selectMeasurement(current: number, rowId?: number) {
    if (comparing) setCompareCurrent(Number(current.toFixed(6)))
    else if (rowId != null) selectPoint(rowId)
  }
  const currentComparison = differences.find((row) => row.currentA === activeCurrent)
  const lines: ReportLine[] = details.map((item, index) => ({
    key: `series${index}`,
    label: comparing ? (labels.get(item.record.id) ?? recordLabel(item.record)) : metric.label,
    color: comparing ? colorFor(item.record.id) : "var(--app-accent)",
    showPoints: true,
    lineWidth: comparing ? 2 : 3,
  }))
  if (!comparing && analysis.result?.fit)
    lines.push({ key: "fit", label: "线性拟合（计算）", color: "var(--muted-foreground)", dash: [6, 4], lineWidth: 1.5 })
  const annotatedPoint = comparing
    ? measuredCurrentMatch(details[baselineIndex]?.points ?? [], activeCurrent ?? NaN).item
    : currentPoint
  const annotations =
    annotatedPoint && finite(annotatedPoint[metricKey])
      ? [
          {
            x: annotatedPoint.currentA,
            y: annotatedPoint[metricKey],
            label: `${comparing ? "当前电流 " : ""}${compactReading(annotatedPoint.currentA, 6)} A`,
            color: comparing && baseId ? colorFor(baseId) : "var(--app-accent)",
          },
        ]
      : []
  const singleSpectra = useMemo(
    () => spectrumDetails.find((item) => recordKey(item.record) === currentKey)?.spectra ?? [],
    [spectrumDetails, currentKey],
  )
  const selectedSpectrumIndices = useMemo(
    () => (currentRecord ? (spectrumChoices[currentKey] ?? singleSpectra.map((_, index) => index)) : []),
    [currentRecord, currentKey, spectrumChoices, singleSpectra],
  )
  const spectrumMatches = useMemo(
    () =>
      details.map((item) => {
        const spectra = spectrumDetails.find((loaded) => recordKey(loaded.record) === recordKey(item.record))?.spectra ?? []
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
        : curveView === "multiSpectrum" && tab !== "report"
          ? selectedSpectrumIndices.flatMap((index) => (singleSpectra[index] ? [singleSpectra[index]] : []))
          : [singleMatch.item],
    [comparing, spectrumMatches, curveView, selectedSpectrumIndices, tab, singleSpectra, singleMatch.item],
  )
  const spectralRows = useMemo(
    () => (tab === "curves" && curveView !== "metrics" ? spectrumChartRows(displayedSpectra) : []),
    [displayedSpectra, tab, curveView],
  )
  const spectrumLines: ReportLine[] = displayedSpectra.map((spectrum, index) => ({
    key: `series${index}`,
    label: comparing ? (labels.get(details[index]?.record.id) ?? "记录") : `${compactReading(spectrum?.currentA, 6)} A`,
    color: comparing
      ? colorFor(details[index]?.record.id)
      : spectrumColor(curveView === "multiSpectrum" ? selectedSpectrumIndices[index] : index),
    lineWidth: displayedSpectra.length === 1 ? 2.3 : 1.6,
  }))
  const testModes = [
    ...new Set([
      "automatic",
      "manual",
      ...(listing?.records.map((record) => record.testMode).filter(Boolean) ?? []),
      ...(testMode && testMode !== "unrecorded" ? [testMode] : []),
    ]),
  ]
  const pointColumns = DATA_METRICS.filter((item) => detail?.points.some((point) => finite(point[item.key])))
  const warnings = details.flatMap((item) =>
    item.warnings.map((warning) => `${comparing ? `${labels.get(item.record.id)}：` : ""}${warning}`),
  )
  const tabs = comparing
    ? ([
        ["report", "概览", FileChartColumn],
        ["metrics", "曲线叠加", ChartSpline],
        ["spectrum", "同电流光谱", Waves],
        ["points", "数值对照", Table2],
        ["info", "记录信息", FileText],
      ] as const)
    : ([
        ["report", "报告概览", FileChartColumn],
        ["metrics", "指标曲线", ChartSpline],
        ["spectrum", "光谱分析", Waves],
        ["points", "原始测点", Table2],
        ["info", "记录信息", FileText],
      ] as const)
  const activeTab = tab === "curves" ? (curveView === "metrics" ? "metrics" : "spectrum") : tab
  const singlePointView = !comparing && (curveView === "metrics" || curveView === "spectrum")
  const deltaUnit = metric.unit === "%" ? "百分点" : metric.unit
  function matchStatus(index: number, currentA: number, value: number | null, ambiguous: boolean) {
    if (ambiguous) return "重复电流点"
    if (!finite(value)) return "缺测"
    return measuredCurrentMatch(details[index].points, currentA).status
  }
  function deltaText(value: number | null, base: number | null) {
    if (!finite(value) || !finite(base)) return "Δ 不可计算"
    const delta = value - base
    return `Δ ${signed(delta)} ${deltaUnit} · ${base === 0 ? "基准为 0，相对差不可计算" : `${signed((delta / base) * 100)}%`}`
  }

  const comparisonWarnings: string[] = []
  if (comparing) {
    if (new Set(details.map((item) => item.record.temperature || "未记录")).size > 1) {
      comparisonWarnings.push("测试温度不同")
    }
    if (details.some((item) => item.record.flowStatus !== "completed")) {
      comparisonWarnings.push("部分测试未完成或状态未知，测点可能不完整")
    }
  }

  const filtered = !!(sn || station || status || testMode || dateMode !== "all")
  const showLibrary = libraryOpen || !reading
  const overview = !historyMode && tab === "report"

  function toggleLibrary() {
    setFocusMode(false)
    setLibraryOpen((open) => !open)
  }
  useEffect(() => {
    if (!visible || !enabled) return
    function navigate(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || isModalOpen() || sourceOpen || importLock.current) return
      const target = event.target as HTMLElement
      if (target.closest("[role=dialog],.native-select,[role=listbox]")) return
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault()
        setFocusMode(false)
        setLibraryOpen(true)
        searchBox.current?.focus()
        searchBox.current?.select()
        return
      }
      if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey) return
      if (event.key === "Escape") {
        if (focusMode) setFocusMode(false)
        else if (libraryOpen) {
          setLibraryOpen(false)
          searchBox.current?.blur()
        } else if (!overview) openTool("report")
        return
      }
      if (target !== searchBox.current && target.closest("input, select, textarea, [contenteditable=true]")) return
      if (
        (event.key === "ArrowDown" || event.key === "ArrowUp") &&
        !listBusy &&
        listing?.records.length &&
        (showLibrary || overview)
      ) {
        event.preventDefault()
        const records = listing.records
        const current = records.findIndex((r) => r.id === currentRecord?.id)
        const i = Math.max(0, Math.min(records.length - 1, current + (event.key === "ArrowUp" ? -1 : 1)))
        viewRecord(records[i])
        return
      }
      if (!overview || target === searchBox.current || busy || error) return
      const size = comparing ? currents.length : validPoints.length
      if (!size || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return
      event.preventDefault()
      if (comparing && event.key === "End") {
        resetCurrent()
        return
      }
      const at = comparing ? currents.indexOf(activeCurrent) : currentPoint ? validPoints.indexOf(currentPoint) : 0
      const i =
        event.key === "Home"
          ? 0
          : event.key === "End"
            ? size - 1
            : Math.max(0, Math.min(size - 1, at + (event.key === "ArrowRight" ? 1 : -1)))
      if (comparing) setCompareCurrent(currents[i])
      else selectPoint(validPoints[i].rowId)
    }
    document.addEventListener("keydown", navigate)
    return () => document.removeEventListener("keydown", navigate)
  })

  if (!visible) return null

  const toolbar = (
    <div className="data-browser db-command">
      <div className="db-filter-row" data-tauri-drag-region>
        <h1 className="sr-only">数据浏览</h1>
        {demo && (
          <span className="db-demo" title="虚拟数据演示 · 不连接仪器，不写入正式数据库">
            模拟数据
          </span>
        )}
        <div className="db-grow" data-tauri-drag-region />
        <div className="db-search">
          <Search size={18} />
          <input
            ref={searchBox}
            type="text"
            aria-label="搜索 SN"
            autoComplete="off"
            value={sn}
            disabled={!enabled}
            placeholder="查找 SN"
            aria-keyshortcuts="Control+K Meta+K"
            onFocus={() => setLibraryOpen(true)}
            onClick={() => setLibraryOpen(true)}
            onChange={(e) => {
              setLibraryOpen(true)
              filter(() => setSn(e.target.value))
            }}
          />
          {sn && (
            <button
              type="button"
              aria-label="清除 SN"
              onClick={() => {
                filter(() => setSn(""))
                searchBox.current?.focus()
              }}
            >
              <X size={16} />
            </button>
          )}
        </div>
        <div className="db-grow" data-tauri-drag-region />
        <Button
          variant="outline"
          size="sm"
          title="刷新"
          aria-label="刷新"
          disabled={!enabled}
          aria-disabled={!enabled || listBusy || importBusy}
          onClick={() => {
            if (!listBusy && !importLock.current) setRefresh((value) => value + 1)
          }}
        >
          <RefreshCw size={15} className={listBusy ? "animate-spin" : ""} />
        </Button>
        <div className="db-source-anchor" ref={sourceAnchor}>
          <Button
            variant="outline"
            size="sm"
            disabled={!enabled}
            aria-expanded={sourceOpen}
            aria-controls="db-source-options"
            title="切换数据源"
            onClick={() => setSourceOpen((value) => !value)}
          >
            {source === "database" ? <Database size={17} /> : <FolderOpen size={17} />}
            <span>{source === "database" ? "测试数据库" : "Excel 文件"}</span>
            <ChevronDown size={14} />
          </Button>
          {sourceOpen && (
            <div
              {...busyInteraction(() => importLock.current)}
              aria-busy={importBusy}
              id="db-source-options"
              className="db-source-options"
            >
              <div className="db-filter-row">
                <div className="db-view-switch" role="group" aria-label="数据来源">
                  <button aria-pressed={source === "database"} disabled={!enabled} onClick={() => changeSource("database")}>
                    <Database size={15} />
                    测试数据库
                  </button>
                  <button aria-pressed={source === "excel"} disabled={!enabled} onClick={() => changeSource("excel")}>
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
                  <Button type="button" variant="outline" size="sm" disabled={!enabled} onClick={() => void chooseDirectory()}>
                    选择目录
                  </Button>
                  <Button
                    type="submit"
                    variant="outline"
                    size="sm"
                    disabled={!enabled}
                    aria-disabled={!enabled || listBusy || importBusy}
                  >
                    读取目录
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="w-36 shrink-0"
                    aria-busy={importBusy}
                    disabled={!enabled || !root}
                    aria-disabled={importBusy || listBusy || !enabled || !root}
                    onClick={() => void importRecords()}
                  >
                    {importBusy ? "正在导入…" : "导入已完成测试"}
                  </Button>
                </form>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  )

  return (
    <section className="data-browser db-root" aria-label="数据浏览" data-focus={focusMode}>
      {toolbarHost ? createPortal(toolbar, toolbarHost) : toolbar}

      {!enabled && <div className="db-notice">{disabledReason || "数据浏览已锁定"}</div>}
      {listError && (
        <div className="db-notice is-error" role="alert">
          {listError}{" "}
          <Button variant="ghost" size="sm" disabled={!enabled || listBusy} onClick={() => setRefresh((v) => v + 1)}>
            重新读取
          </Button>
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
      <div className="db-workspace" inert={!enabled} data-comparing={comparing} data-library={showLibrary} data-empty={!reading}>
        {showLibrary && (
          <section className="db-list-panel" aria-label="选择测试记录">
            <div className="archive-results">
              <div className="archive-tools">
                <h3>{filtered ? "查询结果" : "测试记录"}</h3>
                <span role="status">{listBusy ? "查询中…" : `${listing?.total ?? 0} 条`}</span>
                <div className="db-grow" />
                {filtered && (
                  <button
                    className="archive-reset"
                    onClick={() =>
                      filter(() => {
                        setSn("")
                        setStation("")
                        setStatus("")
                        setTestMode("")
                        setDateMode("all")
                        setFrom("")
                        setTo("")
                      })
                    }
                  >
                    清除筛选
                  </button>
                )}
                <button aria-expanded={filtersOpen} className="db-head-button" onClick={() => setFiltersOpen((open) => !open)}>
                  <SlidersHorizontal size={15} />
                  筛选
                </button>
                {reading && (
                  <button className="db-head-button" aria-label="收起列表" onClick={toggleLibrary}>
                    <X size={17} />
                  </button>
                )}
              </div>
              {filtersOpen && (
                <div className="archive-filters">
                  <label>
                    <NativeSelect
                      aria-label="日期范围"
                      value={dateMode}
                      disabled={!enabled}
                      onChange={(value) => filter(() => setDateMode(value))}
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
                      onChange={(value) => filter(() => setTestMode(value))}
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
                      onChange={(value) => filter(() => setStation(value))}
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
                        onChange={(value) => filter(() => setStatus(value))}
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
              )}
              {filtersOpen && dateMode === "custom" && (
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
              <RecordLibrary
                records={listing?.records ?? []}
                active={enabled && !listBusy && scanStamp.current === stamp}
                checked={compareRecordIds}
                colorFor={colorFor}
                currentId={comparing ? (baselineRecordId ?? undefined) : currentRecord?.id}
                load={loadDetail}
                onView={viewRecord}
                onToggle={toggleCompare}
                emptyText={
                  listBusy
                    ? "正在读取测试记录…"
                    : source === "excel" && !root
                      ? "请选择 Excel 目录"
                      : listError
                        ? "测试记录读取失败"
                        : "未找到测试记录"
                }
              />
              {!!compareTargets.length && (
                <div className="db-chosen">
                  <span>
                    {compareTargets.length === 1
                      ? "已选 1 条 · 再勾 1 条立即对比"
                      : "已选 " + compareTargets.length + " / " + MAX_COMPARISONS}
                  </span>
                  <div className="db-grow" />
                  {compareTargets.map((r, i) => (
                    <button
                      key={r.id}
                      style={{ color: colorFor(r.id) }}
                      title={"移除 " + recordLabel(r)}
                      aria-label={"移除 " + recordLabel(r)}
                      onClick={() => toggleCompare(r)}
                    >
                      {i + 1}
                      <X size={12} />
                    </button>
                  ))}
                  <button onClick={() => showSelection([])}>清空</button>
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
                    disabled={!enabled || page <= 1}
                    aria-disabled={listBusy || !enabled || page <= 1}
                    onClick={() => {
                      if (!listBusy) setPage((value) => value - 1)
                    }}
                  >
                    <ChevronLeft size={16} />
                  </Button>
                  <Button
                    aria-label="下一页"
                    variant="ghost"
                    size="sm"
                    disabled={!enabled || page >= (listing?.pageCount ?? 1)}
                    aria-disabled={listBusy || !enabled || page >= (listing?.pageCount ?? 1)}
                    onClick={() => {
                      if (!listBusy) setPage((value) => value + 1)
                    }}
                  >
                    <ChevronRight size={16} />
                  </Button>
                </div>
              </footer>
            </div>
          </section>
        )}
        {reading && (
          <article className="db-detail-panel" aria-label="测试详情">
            {enabled && (
              <ReportHeading
                targets={targets}
                details={details}
                comparing={comparing}
                baseId={baseId ?? baselineRecordId ?? undefined}
                colors={reportColors}
                recent={recent}
                selected={compareRecordIds}
                historyBusy={history.busy}
                focusMode={focusMode}
                toggleFocus={() => {
                  setFocusMode((v) => !v)
                  setLibraryOpen(false)
                }}
                onView={viewRecord}
                onToggle={toggleCompare}
                showSingle={showSingle}
                startComparison={startComparison}
                openLibrary={toggleLibrary}
                setBase={setBaselineRecordId}
                replace={replaceComparison}
                activeTool={historyMode ? "history" : activeTab}
                openTool={openTool}
                resetCurrent={resetCurrent}
                fileBusy={fileBusy}
                fileAction={fileAction}
              />
            )}
            {!historyMode && !overview && (
              <div className="db-viewbar">
                <div className="db-segmented-tabs" role="tablist" aria-label="详情视图">
                  {tabs.map(([id, label, Icon]) => (
                    <button
                      key={id}
                      role="tab"
                      aria-selected={activeTab === id}
                      aria-controls="db-analysis-panel"
                      onClick={() => openTool(id)}
                    >
                      <Icon size={16} />
                      {label}
                    </button>
                  ))}
                </div>
              </div>
            )}
            <div
              id="db-analysis-panel"
              role={historyMode || overview ? "region" : "tabpanel"}
              aria-label={historyMode ? "产品履历" : tabs.find(([id]) => id === activeTab)?.[1]}
              className="db-detail-scroll"
              data-report={overview}
              ref={detailScroll}
              aria-busy={busy}
            >
              {!enabled ? null : historyMode ? (
                history.busy && !history.records.length ? (
                  <div className="db-empty">正在查询同 SN 测试摘要…</div>
                ) : history.error ? (
                  <div role="alert" className="db-notice">
                    {history.error}
                  </div>
                ) : (
                  <ProductHistory
                    key={historySn}
                    records={history.records}
                    load={loadDetail}
                    onBack={() => setHistorySn(null)}
                    onView={viewRecord}
                    chosen={compareRecordIds}
                    onToggle={toggleCompare}
                    onCompare={() => startComparison()}
                  />
                )
              ) : !ready && listError ? null : busy || !ready ? (
                <div className="db-empty">正在读取测试数据…</div>
              ) : error ? (
                <div className="db-notice is-error" role="alert">
                  {error}
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => {
                      if (!listBusy && !importLock.current) setRefresh((value) => value + 1)
                    }}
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
                  {overview && (
                    <>
                      {comparing && highestCommon == null && (
                        <div role="status" className="db-notice">
                          无共同实测电流，缺测项不计算差值。
                        </div>
                      )}
                      <div className="db-stage">
                        <TestReport
                          details={details}
                          point={comparing ? undefined : currentPoint}
                          current={selectedCurrent}
                          baselineIndex={baselineIndex}
                          metricKey={metricKey}
                          labels={reportLabels}
                          colors={reportColors}
                          changeMetric={changeMetric}
                        >
                          <FocusedReportPlots
                            details={details}
                            point={comparing ? undefined : currentPoint}
                            current={selectedCurrent}
                            baselineIndex={baselineIndex}
                            metricKey={metricKey}
                            colors={reportColors}
                            labels={reportLabels}
                            pending={spectraBusy}
                            error={spectraError}
                            retry={() => setSpectraRetry((v) => v + 1)}
                            spectra={displayedSpectra}
                            spectrumStatus={comparing ? undefined : singleMatch.status}
                            inspect={openTool}
                            select={selectMeasurement}
                          />
                        </TestReport>
                      </div>
                    </>
                  )}
                  {comparing && !overview && (
                    <div className="db-comparison-heading">
                      {(tab === "points" || (tab === "curves" && curveView === "metrics")) && (
                        <label>
                          指标
                          <NativeSelect
                            aria-label="分析指标"
                            value={metricKey}
                            disabled={!availableMetrics.length}
                            onChange={(value) => changeMetric(value as DataMetricKey)}
                          >
                            {!availableMetrics.length && <option value="powerW">无可用指标</option>}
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
                        <NativeSelect aria-label="基准记录" value={baseId ?? ""} onChange={(value) => setBaselineRecordId(value)}>
                          {details.map((item) => (
                            <option key={item.record.id} value={item.record.id}>
                              {labels.get(item.record.id)}
                            </option>
                          ))}
                        </NativeSelect>
                      </label>
                    </div>
                  )}
                  {comparing && !overview && (
                    <div className="db-chart-legend" aria-label="比较记录图例">
                      {details.map((item) => (
                        <span key={item.record.id} data-record-id={item.record.id} title={recordLabel(item.record)}>
                          <i style={{ background: colorFor(item.record.id) }} />
                          {labels.get(item.record.id)}
                          {item.record.id === baseId && <b>基准</b>}
                        </span>
                      ))}
                    </div>
                  )}
                  {!overview && comparisonWarnings.length > 0 && (
                    <p className="db-comparison-warning" role="status">
                      <TriangleAlert size={16} />
                      {comparisonWarnings.join(" · ")}
                    </p>
                  )}
                  {tab === "curves" && (
                    <>
                      {!comparing && activeTab === "spectrum" && (
                        <div className="db-view-switch" role="group" aria-label="光谱分析模式">
                          {(
                            [
                              ["spectrum", "单点光谱", Waves],
                              ["multiSpectrum", "多电流叠加", Layers],
                              ["evolution", "光谱演变", BarChart3],
                            ] as const
                          ).map(([mode, label, Icon]) => (
                            <button key={mode} aria-pressed={curveView === mode} onClick={() => setCurveView(mode)}>
                              <Icon size={15} />
                              {label}
                            </button>
                          ))}
                        </div>
                      )}
                      {!comparing && detail && curveView === "metrics" && (
                        <>
                          <label className="db-thermal-trigger">
                            <input
                              type="checkbox"
                              checked={thermalEnabled}
                              onChange={(event) => setThermalEnabled(event.target.checked)}
                            />
                            热阻与结温
                          </label>
                          <ThermalAnalysis
                            key={detail.record.id + ":" + detail.record.version}
                            detail={detail}
                            enabled={thermalEnabled}
                          />
                        </>
                      )}
                      <div className="db-inspector" data-side={singlePointView && !!currentPoint}>
                        {singlePointView && currentPoint && (
                          <div className="db-current-point" aria-label="当前测试点读数">
                            <div className="db-current-label">
                              <strong>测试点</strong>
                              <span>
                                {curveView === "metrics"
                                  ? `测点 ${validPoints.indexOf(currentPoint) + 1} / ${validPoints.length}`
                                  : `${compactReading(currentPoint.currentA, 6)} A`}
                              </span>
                              <button onClick={() => setTab("points")}>查看表格</button>
                            </div>
                            <div className="db-channels" role="group" aria-label="分析指标">
                              {availableMetrics.map((item) => (
                                <button
                                  key={item.key}
                                  title={`查看${item.label}随电流变化的曲线`}
                                  aria-pressed={curveView === "metrics" && metricKey === item.key}
                                  onClick={() => {
                                    changeMetric(item.key)
                                    setCurveView("metrics")
                                  }}
                                >
                                  <span>{item.label}</span>
                                  <strong>
                                    {numberText(currentPoint[item.key])} <small>{item.unit}</small>
                                  </strong>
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
                                  <span>电流 {compactReading(currentPoint.currentA, 6)} A</span>
                                </div>
                              ) : (
                                <strong>
                                  {metric.label}—电流{comparing ? "叠加" : "曲线"}
                                </strong>
                              )}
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
                                  onPointSelect={
                                    comparing
                                      ? (rowIndex) => {
                                          const x = comparisonChartRows[rowIndex]?.currentA
                                          if (finite(x)) selectMeasurement(x)
                                        }
                                      : (rowIndex) => {
                                          const row = analysis.chartRows[rowIndex]
                                          if (!row) return
                                          if (analysis.state.enabled) analysis.selectChartPoint(row.rowId)
                                          else selectPoint(row.rowId)
                                        }
                                  }
                                />
                              ) : (
                                <div className="db-empty">未记录有效的{metric.label}数据</div>
                              )}
                              {!!rows.length && <span className="db-axis-label">电流 (A)</span>}
                            </div>
                          </div>
                        ) : (
                          <div className="db-spectrum-section" aria-busy={spectraBusy}>
                            {spectraError && (
                              <div className="db-notice is-error">
                                光谱读取失败：{spectraError}
                                <Button size="sm" variant="ghost" onClick={() => setSpectraRetry((value) => value + 1)}>
                                  重试光谱
                                </Button>
                              </div>
                            )}
                            {spectraBusy ? (
                              <div className="db-chart db-empty">正在读取光谱…</div>
                            ) : curveView === "evolution" && !comparing ? (
                              <SpectralWaterfallChart spectra={singleSpectra} sn={detail?.record.sn} />
                            ) : (
                              <>
                                {curveView === "multiSpectrum" && !comparing && currentRecord && (
                                  <SpectrumPicker
                                    spectra={singleSpectra}
                                    selected={selectedSpectrumIndices}
                                    onChange={(indices) =>
                                      setSpectrumChoices((previous) => ({
                                        ...previous,
                                        [currentKey]: indices,
                                      }))
                                    }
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
                                      ? `${compactReading(activeCurrent, 6)} A`
                                      : curveView === "spectrum"
                                        ? `${compactReading(currentPoint?.currentA, 6)} A · ${singleMatch.status}`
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
                                      {curveView === "multiSpectrum" && singleSpectra.length
                                        ? "请选择要叠加的电流"
                                        : `此电流无可用光谱${singleMatch.status === "重复电流点" && !comparing ? "：重复电流点，请使用多电流光谱逐条核对" : ""}`}
                                    </div>
                                  )}
                                  {!!spectralRows.length && <span className="db-axis-label">波长 (nm)</span>}
                                </div>
                              </>
                            )}
                          </div>
                        )}
                      </div>
                      {(comparing || singlePointView) && (
                        <PointNavigator
                          comparing={comparing}
                          onPeak={
                            !comparing && peakPoint
                              ? () => {
                                  selectPoint(peakPoint.rowId)
                                  setCurveView("metrics")
                                  changeMetric("powerW")
                                }
                              : undefined
                          }
                          values={comparing ? currents : validPoints.map((point) => point.currentA)}
                          index={
                            comparing
                              ? Math.max(0, currents.indexOf(activeCurrent))
                              : currentPoint
                                ? validPoints.indexOf(currentPoint)
                                : 0
                          }
                          onChange={(index) =>
                            comparing ? setCompareCurrent(currents[index]) : selectPoint(validPoints[index].rowId)
                          }
                        />
                      )}
                      {!comparing && detail && curveView === "metrics" && (
                        <Characterization detail={detail} metricKey={metricKey} analysis={analysis} />
                      )}
                      {comparing && (
                        <div className="db-current-comparison">
                          <div className="db-table-scroll">
                            <table className="db-data-table db-current-table">
                              <thead>
                                <tr>
                                  <th>记录 · 当前 {compactReading(activeCurrent, 6)} A</th>
                                  <th>{curveView === "metrics" ? `${metric.label} (${metric.unit})` : "光谱"}</th>
                                  <th>{curveView === "metrics" ? "相对基准" : "实测电流 (A)"}</th>
                                  <th>匹配状态</th>
                                </tr>
                              </thead>
                              <tbody>
                                {details.map((item, index) => {
                                  const value = currentComparison?.values[index] ?? null
                                  const base = currentComparison?.values[baselineIndex] ?? null
                                  const match = spectrumMatches[index]
                                  return (
                                    <tr key={item.record.id}>
                                      <td title={labels.get(item.record.id)}>{labels.get(item.record.id)}</td>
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
                                              currentComparison?.ambiguous[index] ?? false,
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
                                <tr key={row.currentA} data-selected={row.currentA === activeCurrent}>
                                  <td>
                                    <button
                                      aria-label={`查看 ${compactReading(row.currentA, 6)} A 对比曲线`}
                                      onClick={() => {
                                        setCompareCurrent(row.currentA)
                                        setTab("report")
                                        setCurveView("metrics")
                                      }}
                                    >
                                      {compactReading(row.currentA, 6)}
                                    </button>
                                  </td>
                                  {row.values.map((value, index) => (
                                    <td key={details[index].record.id}>
                                      {row.ambiguous[index] ? (
                                        "重复电流点"
                                      ) : finite(value) ? (
                                        <>
                                          {numberText(value)}
                                          {matchStatus(index, row.currentA, value, false) === "容差匹配" && "（容差匹配）"}
                                          {index !== baselineIndex && <div>{deltaText(value, row.values[baselineIndex])}</div>}
                                        </>
                                      ) : (
                                        "缺测"
                                      )}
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
                          <span>当前 #{currentPoint ? validPoints.indexOf(currentPoint) + 1 : "未选择"}</span>
                          <button onClick={() => setTab("curves")}>{curveView === "metrics" ? "指标曲线" : "光谱分析"}</button>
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
                                  data-selected={point.rowId === currentPoint?.rowId}
                                  onClick={() => finite(point.currentA) && selectPoint(point.rowId)}
                                >
                                  <td>
                                    <button
                                      disabled={!finite(point.currentA)}
                                      aria-label={`选择测试点 ${index + 1}`}
                                      aria-pressed={point.rowId === currentPoint?.rowId}
                                      onClick={() => selectPoint(point.rowId)}
                                    >
                                      {index + 1}
                                      {point.rowId === currentPoint?.rowId ? " · 当前" : ""}
                                    </button>
                                  </td>
                                  <td>{finite(point.currentA) ? compactReading(point.currentA, 6) : "缺测"}</td>
                                  {pointColumns.map((item) => (
                                    <td key={item.key}>{finite(point[item.key]) ? numberText(point[item.key]) : "缺测"}</td>
                                  ))}
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    ))}
                  {tab === "info" && comparing && <TestConditionDiff details={details} baselineRecordId={baseId ?? null} />}
                  {tab === "info" &&
                    details.map((item) => (
                      <section className="db-info-section" key={item.record.id}>
                        <h3>{comparing ? labels.get(item.record.id) : "记录来源与测试条件"}</h3>
                        <dl className="db-info">
                          {Object.entries({
                            SN: item.record.sn,
                            测试时间: timeText(item.record.timeMs),
                            时间来源: item.record.timeSource === "session" ? "会话时间" : "文件修改时间",
                            测试模式: modeText(item.record.testMode),
                            测试站: item.record.station,
                            工位编号: item.record.stationId,
                            温度: item.record.temperature,
                            "Session ID": item.record.sessionId,
                            数据来源: item.record.storage === "database" ? "测试数据库" : "Excel 目录",
                            文件路径: item.record.sourcePath,
                            流程状态: `${flowLabel(item.record.flowStatus)}（不代表产品合格判定）`,
                            读取状态: item.record.readStatus === "readable" ? "可读取" : `读取失败：${item.record.error}`,
                            文件版本: item.record.version,
                            测试点数量: String(item.record.pointCount),
                            有效点数量: String(item.record.validPointCount),
                            最小电流: finite(item.record.minimumCurrentA)
                              ? `${compactReading(item.record.minimumCurrentA, 6)} A`
                              : "未记录",
                            最大电流: finite(item.record.maximumCurrentA)
                              ? `${compactReading(item.record.maximumCurrentA, 6)} A`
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
                            disabled={!item.record.sourcePath}
                            aria-disabled={fileBusy || !item.record.sourcePath}
                            onClick={() => void fileAction(item.record, false)}
                          >
                            打开原始 Excel
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={!item.record.sourcePath}
                            aria-disabled={fileBusy || !item.record.sourcePath}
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
                              {Object.entries(item.metadata).map(([key, value]) => (
                                <div className="db-info-row" key={key}>
                                  <dt>{key}</dt>
                                  <dd>{value || "未记录"}</dd>
                                </div>
                              ))}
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
                  {tab !== "info" && !!warnings.length && !demo && (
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
        )}
      </div>
    </section>
  )
})
