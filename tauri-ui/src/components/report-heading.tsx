import { useMemo, type ReactNode } from "react"
import { Popover } from "radix-ui"
import {
  ArrowLeft,
  ArrowLeftRight,
  CalendarDays,
  ChartSpline,
  Check,
  ChevronDown,
  CirclePlus,
  Ellipsis,
  FileText,
  FolderOpen,
  History,
  Info,
  Layers,
  ListChecks,
  Maximize2,
  Minimize2,
  Table2,
  TriangleAlert,
  Waves,
  X,
} from "lucide-react"
import {
  MAX_COMPARISONS,
  compareMetadata,
  flowLabel,
  recordLabel,
  timeText,
  type DataDetail,
  type DataRecord,
} from "@/lib/data-browser"
import { canCompare } from "@/lib/report-selection"

export type ReportTool = "report" | "points" | "info" | "metrics" | "spectrum" | "multiSpectrum" | "evolution" | "history"
function Menu({
  trigger,
  label,
  children,
  align = "start",
}: {
  trigger: ReactNode
  label: string
  children: ReactNode
  align?: "start" | "end"
}) {
  return (
    <Popover.Root>
      <Popover.Trigger className="db-head-button" aria-label={label} title={label}>
        {trigger}
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content className="db-popover" align={align} sideOffset={6} collisionPadding={10} aria-label={label}>
          {children}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  )
}
function Action({ children, disabled, onClick }: { children: ReactNode; disabled?: boolean; onClick: () => void }) {
  return (
    <Popover.Close disabled={disabled} onClick={onClick}>
      {children}
    </Popover.Close>
  )
}

type Props = {
  targets: DataRecord[]
  details: DataDetail[]
  comparing: boolean
  baseId?: string
  colors: string[]
  recent: DataRecord[]
  selected: string[]
  historyBusy: boolean
  focusMode: boolean
  toggleFocus: () => void
  onView: (record: DataRecord) => void
  onToggle: (record: DataRecord) => void
  showSingle: () => void
  startComparison: (all?: boolean) => void
  openLibrary: () => void
  setBase: (id: string) => void
  replace: (index: number, record: DataRecord) => void
  activeTool: ReportTool
  openTool: (tool: ReportTool) => void
  resetCurrent: () => void
  fileBusy: boolean
  fileAction: (record: DataRecord, locate: boolean) => void
}

export function ReportHeading(props: Props) {
  const { targets, details, comparing, recent, selected, activeTool, openTool, baseId } = props
  const record = targets[0]
  const commonSn = record?.sn && targets.every((r) => r.sn === record.sn)
  const sameProduct = targets.length === 1 || commonSn
  const usable = useMemo(() => recent.filter(canCompare), [recent])
  const conditions = useMemo(
    () => (comparing && details.length > 1 ? compareMetadata(details, baseId ?? null) : undefined),
    [comparing, details, baseId],
  )
  if (!record) return null
  const showReport = activeTool === "report"
  const incomplete = targets.filter((r) => r.flowStatus !== "completed")
  const conditionLabel = incomplete.length
    ? comparing
      ? "含未完成记录"
      : flowLabel(record.flowStatus)
    : conditions?.differentCount
      ? "条件不同"
      : conditions?.missingCount
        ? "条件缺失"
        : "测试条件"
  const warning = incomplete.length || conditions?.differentCount || conditions?.missingCount
  const pickHistory = (i: number) =>
    recent.map((r) => {
      const current = r.id === targets[i].id
      const isUsed = targets.some((other) => other.id === r.id)
      return (
        <Action
          key={r.id}
          disabled={comparing && ((!current && isUsed) || !canCompare(r))}
          onClick={() => {
            if (!current) comparing ? props.replace(i, r) : props.onView(r)
          }}
        >
          <time>{timeText(r.timeMs)}</time>
          <span>{r.station || "未记录"}</span>
          <span>{r.temperature}</span>
          {current && <Check size={16} />}
        </Action>
      )
    })
  const showHistory = !!commonSn && recent.length > 0
  const quickCompare = usable.length > 1 && (
    <Action onClick={() => props.startComparison(true)}>
      <ArrowLeftRight />
      对比同 SN
    </Action>
  )
  const compareOption = !comparing && (
    <Action
      onClick={() => props.onToggle(record)}
      disabled={!canCompare(record) || (!selected.includes(record.id) && selected.length >= MAX_COMPARISONS)}
    >
      <CirclePlus />
      {selected.includes(record.id) ? "移出对比" : "加入对比"}
    </Action>
  )
  const title = sameProduct ? record.sn || record.fileName : targets.length + " 条记录对比"
  return (
    <header className="db-report-header">
      <div className="db-titleline">
        {!showReport && (
          <button aria-label="返回概览" title="返回概览" className="db-head-button" onClick={() => openTool("report")}>
            <ArrowLeft />
          </button>
        )}
        <button
          className="db-sn"
          title={title + " · 展开测试记录"}
          aria-label={"测试记录 " + title}
          onClick={props.openLibrary}
        >
          <span>{title}</span>
          <ChevronDown />
        </button>
        <div className="db-switch" role="group" aria-label="记录模式">
          <button aria-pressed={!comparing} onClick={props.showSingle}>
            单条
          </button>
          <button aria-pressed={comparing} onClick={() => props.startComparison()}>
            对比
          </button>
        </div>
        <div className="db-grow" />
        {!comparing && showHistory && usable.length > 1 && (
          <button
            className="db-head-button db-quick-compare"
            title="对比最近最多 5 次测试"
            onClick={() => props.startComparison(true)}
          >
            <ArrowLeftRight />
            对比同 SN
          </button>
        )}
        {showHistory && (
          <Menu
            align="end"
            label="同 SN 测试记录"
            trigger={
              <>
                <CalendarDays />
                <span className="db-history-count">{recent.length} 次测试</span>
              </>
            }
          >
            <Action onClick={() => openTool("history")}>
              <History />
              趋势时间线
            </Action>
            {comparing && quickCompare}
            <hr />
            {recent.map((r) => (
              <Action key={r.id} onClick={() => props.onView(r)}>
                <time>{timeText(r.timeMs)}</time>
                <span>{r.station || "未记录"}</span>
                <span>{r.temperature}</span>
                {targets.some((t) => t.id === r.id) && <Check />}
              </Action>
            ))}
          </Menu>
        )}
        <Menu align="end" label="分析与文件" trigger={<Ellipsis />}>
          {showReport ? (
            <Action onClick={props.resetCurrent}>
              <ListChecks />
              {comparing ? "最高共同电流" : "定位最大功率"}
            </Action>
          ) : (
            <Action onClick={() => openTool("report")}>
              <ArrowLeft />
              返回概览
            </Action>
          )}
          {compareOption}
          <Action onClick={() => openTool("points")}>
            <Table2 />
            {comparing ? "逐点数值对照" : "原始测点表"}
          </Action>
          <Action onClick={() => openTool("metrics")}>
            <ChartSpline />
            {comparing ? "指标曲线叠加" : "特征分析与热阻"}
          </Action>
          <Action onClick={() => openTool("spectrum")}>
            <Waves />
            {comparing ? "同电流光谱" : "单点光谱"}
          </Action>
          {!comparing && (
            <>
              <Action onClick={() => openTool("multiSpectrum")}>
                <Layers />
                多电流叠加
              </Action>
              <Action onClick={() => openTool("evolution")}>
                <ChartSpline />
                光谱演变
              </Action>
            </>
          )}
          <Action onClick={() => openTool("info")}>
            <Info />
            {comparing ? "测试条件与文件" : "记录与设备信息"}
          </Action>
          {!comparing && (
            <>
              <hr />
              <Action disabled={!record.sourcePath || props.fileBusy} onClick={() => props.fileAction(record, false)}>
                <FileText />
                打开原始 Excel
              </Action>
              <Action disabled={!record.sourcePath || props.fileBusy} onClick={() => props.fileAction(record, true)}>
                <FolderOpen />
                在文件夹中显示
              </Action>
            </>
          )}
        </Menu>
        <button
          className="db-head-button"
          aria-label={props.focusMode ? "退出专注" : "专注模式"}
          title={props.focusMode ? "退出专注" : "专注模式"}
          onClick={props.toggleFocus}
        >
          {props.focusMode ? <Minimize2 /> : <Maximize2 />}
        </button>
      </div>
      <div className="db-context" data-many={targets.length > 2}>
        {targets.map((r, i) => {
          const isBase = comparing && r.id === baseId
          const stamp = timeText(r.timeMs)
          const sameDay = targets.every((t) => timeText(t.timeMs).slice(0, 10) === stamp.slice(0, 10))
          const brief = stamp.length === 19 ? stamp.slice(sameDay ? 11 : 5, 16) : stamp
          const station = r.station || "站别未记录"
          const context = recordLabel(r) + (r.timeSource === "modified" ? "（文件修改时间）" : "")
          return (
            <div key={r.id} className="db-sample">
              {i === 1 && targets.length === 2 && (
                <button
                  className="db-head-button db-swap"
                  aria-label="交换基准"
                  title="交换基准"
                  onClick={() => props.setBase(targets[isBase ? 0 : 1].id)}
                >
                  <ArrowLeftRight />
                </button>
              )}
              <button
                className="db-head-button db-sample-text"
                title={context}
                aria-label={comparing ? (isBase ? "基准 " : "设为基准 ") + context : context}
                onClick={() => (comparing ? props.setBase(r.id) : props.openLibrary())}
              >
                <i style={{ background: props.colors[i] }} />
                <strong>{sameProduct ? station : r.sn || r.fileName}</strong>
                {!sameProduct && <span>{station}</span>}
                {r.temperature && <span>{r.temperature}</span>}
                <time>{brief}</time>
                {isBase && <small>基准</small>}
              </button>
              <Menu label={"切换测试记录 " + (i + 1)} trigger={<ChevronDown />}>
                {comparing ? (
                  <Action onClick={() => props.onToggle(r)}>
                    <X />
                    移出对比
                  </Action>
                ) : (
                  compareOption
                )}
                {showHistory && (
                  <>
                    {quickCompare}
                    <hr />
                    {pickHistory(i)}
                  </>
                )}
                <Action onClick={props.openLibrary}>
                  <ListChecks />
                  全部测试记录
                </Action>
              </Menu>
            </div>
          )
        })}
        <div className="db-grow" />
        {props.historyBusy && !recent.length && <span className="db-recent-busy">读取履历…</span>}
        <button
          className="db-head-button db-conditions-button"
          data-warn={!!warning}
          title={incomplete.length ? "部分测试未完成或状态未知，测点可能不完整" : conditionLabel}
          onClick={() => openTool("info")}
        >
          {warning ? <TriangleAlert /> : <Info />}
          {conditionLabel}
          <ChevronDown />
        </button>
      </div>
    </header>
  )
}
