import { useLayoutEffect, useMemo, useRef } from "react"
import { init, use, type ECharts, type ComposeOption } from "echarts/core"
import { LineChart, type LineSeriesOption } from "echarts/charts"
import {
  GridComponent, MarkLineComponent, MarkPointComponent, TooltipComponent,
  type GridComponentOption, type TooltipComponentOption,
} from "echarts/components"
import { SVGRenderer } from "echarts/renderers"
import { compactReading } from "@/lib/report-readings"
import { numberText, timeText } from "@/lib/data-browser"
import { useReportViewport } from "@/hooks/use-report-viewport"
import { currentTicks, horizontalRange, spectrumRange, verticalRange, type Range, type Peak, type Viewport } from "@/lib/report-ranges"
import { reportTraces, type ReportRow } from "@/lib/report-traces"

use([SVGRenderer, LineChart, GridComponent, MarkLineComponent, MarkPointComponent, TooltipComponent])

export type ReportPlotOption = ComposeOption<LineSeriesOption | GridComponentOption | TooltipComponentOption>
export type ReportLine = {
  key: string
  label: string
  color: string
  showPoints?: boolean
  dash?: number[]
  lineWidth?: number
}
type Marker = { x: number; y: number; label: string; color?: string }
type ChartProps = {
  data: readonly ReportRow[]
  xKey: string
  lines: ReportLine[]
  ariaLabel: string
  yLabel: string
  power?: boolean
  spectrumPoint?: { peakWavelengthNm: number | null; fwhmNm: number | null }
  annotations?: Marker[]
  selectedPoints?: Marker[]
  onPointSelect?: (rowIndex: number) => void
}

const tick = new Intl.NumberFormat("en-US", { maximumFractionDigits: 6 })

export function reportTooltip(host: HTMLElement, colors: string[], formatX: (value: number) => string, wavelength: boolean, compact = false): TooltipComponentOption {
  const styles = getComputedStyle(host)
  const ink = styles.getPropertyValue("--app-text")
  const muted = styles.getPropertyValue("--app-text-secondary")
  const paper = styles.getPropertyValue("--app-surface")
  const border = styles.getPropertyValue("--app-border")
  return {
    trigger: "axis", confine: true, transitionDuration: 0, enterable: !compact, hideDelay: compact ? 0 : 100, triggerOn: compact ? "mousemove" : undefined,
    backgroundColor: paper, borderColor: border, padding: [10, 13],
    textStyle: { color: ink, fontFamily: styles.fontFamily, fontSize: parseFloat(styles.fontSize) },
    axisPointer: { type: "line", snap: true, lineStyle: { color: muted, type: "dashed", opacity: .65 } },
    formatter(params) {
      const box = document.createElement("div")
      box.className = "report-hover"
      box.style.maxHeight = Math.max(60, host.clientHeight - 26) + "px"
      box.style.maxWidth = Math.max(120, host.clientWidth - 32) + "px"
      for (const item of Array.isArray(params) ? params : [params]) {
        if (!Array.isArray(item.data)) continue
        const [x, y] = item.data
        if (typeof y !== "number") continue
        if (!box.childElementCount) {
          const title = document.createElement("strong")
          title.textContent = formatX(Number(x))
          box.append(title)
        }
        const row = document.createElement("div")
        const dot = document.createElement("i")
        dot.style.backgroundColor = colors[item.seriesIndex ?? 0] ?? ink
        const label = document.createElement("span")
        label.textContent = item.seriesName ?? ""
        const value = document.createElement("b")
        value.textContent = compact ? String(y) : numberText(y)
        row.append(dot, label, value)
        box.append(row)
      }
      if (box.childElementCount > 7 && wavelength && host.clientWidth >= 520) box.classList.add("is-wide")
      return box
    },
  }
}

function options(host: HTMLElement, props: ChartProps, traces: ReturnType<typeof reportTraces>, domain: Range, peak?: Peak): ReportPlotOption {
  const { xKey, lines, annotations = [], selectedPoints = [] } = props
  const styles = getComputedStyle(host)
  const fontFamily = styles.fontFamily || "sans-serif"
  const fontSize = parseFloat(styles.fontSize)
  const color = (value: string) => value.replace(/^var\((--[\w-]+)\)$/, (_, name) => styles.getPropertyValue(name).trim())
  const muted = color("var(--app-text-secondary)")
  const paper = color("var(--app-surface)")
  const border = color("var(--app-border)")
  const time = xKey === "time"
  const wavelength = xKey === "wavelengthNm"
  const markers = (selectedPoints.length ? selectedPoints : annotations)
    .filter(m => m.x >= domain[0] && m.x <= domain[1])
  const axisLabel = { color: muted, fontFamily, fontSize, margin: 10, hideOverlap: true }
  const series = [...traces.values()]
  const [minY, maxY] = verticalRange(series, domain, wavelength ? "spectrum" : props.power ? "power" : "metric")
  const measuredTicks = !time && !wavelength ? currentTicks(series, domain, host.clientWidth - 60) : undefined
  const timeSpan = domain[1] - domain[0]
  const timeLabel = (value: number) => {
    const stamp = timeText(value)
    if (timeSpan < 5_000) return stamp.slice(11) + "." + String(new Date(value).getMilliseconds()).padStart(3, "0")
    if (timeSpan < 60_000) return stamp.slice(11)
    return timeSpan < 86_400_000 ? stamp.slice(11, 16) : stamp.slice(5, 16)
  }
  const formatX = (value: number) => time ? timeText(value) : wavelength ? numberText(value, 3) + " nm" : tick.format(value) + " A"

  return {
    animation: false,
    grid: { top: 14, bottom: 6, left: 4, right: 14, outerBoundsMode: "same" },
    textStyle: { fontFamily },
    xAxis: {
      type: time ? "time" : "value",
      min: domain[0], max: domain[1],
      splitNumber: time ? Math.max(2, Math.floor(host.clientWidth / 145)) : wavelength ? 6 : host.clientWidth < 720 ? 5 : 10,
      axisLabel: {
        ...axisLabel, customValues: measuredTicks, showMinLabel: !!measuredTicks, showMaxLabel: !!measuredTicks,
        formatter: (n: number) => time ? timeLabel(n) : wavelength ? Number(n.toFixed(3)).toString() : tick.format(n),
      },
      axisTick: { show: false },
      axisLine: { show: true, onZero: false, lineStyle: { color: border } },
      splitLine: { show: false },
    },
    yAxis: {
      type: "value", min: minY, max: maxY, splitNumber: 5,
      axisLine: { show: false }, axisTick: { show: false },
      axisLabel: { ...axisLabel, showMinLabel: minY === 0, showMaxLabel: false, formatter: (n: number) => wavelength ? compactReading(n / 1e3, 8) : tick.format(n) },
      splitLine: { showMinLine: false, showMaxLine: false, lineStyle: { color: border, width: 1 } },
    },
    tooltip: reportTooltip(host, lines.map(line => color(line.color)), formatX, wavelength),
    series: lines.map((line, index): LineSeriesOption => {
      const stroke = color(line.color)
      const samples = traces.get(line.key)!
      const cursor = index === 0 && markers.length > 0
      return {
        type: "line", name: line.label, id: line.key, data: samples,
        encode: { x: 0, y: 1 }, smooth: false, sampling: "none", connectNulls: false,
        showSymbol: line.showPoints || samples.length === 1, symbol: "circle", symbolSize: 6,
        lineStyle: { color: stroke, width: line.lineWidth ?? 2, type: line.dash ?? "solid", cap: "round", join: "round" },
        itemStyle: { color: paper, borderColor: stroke, borderWidth: 1.8 },
        color: stroke,
        emphasis: { scale: 1.5, lineStyle: { width: line.lineWidth ?? 2 } },
        markLine: cursor ? {
          silent: true, symbol: "none", label: { show: false },
          data: markers.map(m => ({ xAxis: m.x, lineStyle: {
            color: color(m.color ?? line.color), type: "dashed", width: 1, opacity: .55,
          } })),
        } : peak?.half && peak.half[0] >= domain[0] && peak.half[1] <= domain[1] ? {
          silent: true, symbol: ["circle", "circle"], symbolSize: 5, label: { show: false },
          lineStyle: { type: "solid", width: 2, color: muted },
          data: [[{ coord: [peak.half[0], peak.y / 2] }, { coord: [peak.half[1], peak.y / 2] }]],
        } : undefined,
        markPoint: cursor ? {
          silent: true, symbol: "circle", symbolSize: selectedPoints.length ? 22 : 11,
          data: markers.map(m => ({
            coord: [m.x, m.y], name: m.label,
            label: { show: !!selectedPoints.length, formatter: m.label, color: paper, fontWeight: 600 },
            itemStyle: { color: color(m.color ?? line.color), borderWidth: 2, borderColor: paper },
          })),
        } : peak && peak.x >= domain[0] && peak.x <= domain[1] ? {
          silent: true, symbol: "circle", symbolSize: 8, label: { show: false },
          itemStyle: { color: stroke, borderColor: paper, borderWidth: 1.5 },
          data: [{ name: "峰值", coord: [peak.x, peak.y] }],
        } : undefined,
      }
    }),
  }
}

/** A hidden tab has no drawable size. Mount when measurable, resize without
 * discarding the instance, and release all renderer resources on unmount. */
export function useReportPlot(
  build: (element: HTMLElement) => ReportPlotOption,
  click?: (chart: ECharts, x: number, y: number) => void,
) {
  const host = useRef<HTMLDivElement>(null)
  const chart = useRef<ECharts | null>(null)
  const latest = useRef({ build, click })
  useLayoutEffect(() => {
    latest.current = { build, click }
    const el = host.current
    if (el?.clientWidth && el.clientHeight) chart.current?.setOption(build(el), true)
  }, [build, click])

  useLayoutEffect(() => {
    const element = host.current!
    function draw() {
      if (!element.clientWidth || !element.clientHeight) return
      if (!chart.current) {
        const instance = init(element, undefined, { renderer: "svg" })
        chart.current = instance
        instance.getZr().on("click", e => latest.current.click?.(instance, e.offsetX, e.offsetY))
      } else chart.current.resize()
      chart.current.setOption(latest.current.build(element), true)
    }
    const size = new ResizeObserver(draw)
    size.observe(element)
    const appearance = new MutationObserver(draw)
    appearance.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-accent", "data-density"] })
    return () => {
      appearance.disconnect()
      size.disconnect()
      chart.current?.dispose()
      chart.current = null
    }
  }, [])
  return { host, chart }
}

export function useReportSurface(
  source: object,
  bounds: Viewport,
  build: (element: HTMLElement, range: Range) => ReportPlotOption,
  click?: (chart: ECharts, x: number, y: number, range: Range) => void,
) {
  const viewport = useReportViewport(source, bounds, element => {
    const instance = chart.current
    if (!instance) return { left: 0, width: element.clientWidth }
    const left = instance.convertToPixel({ xAxisIndex: 0 }, viewport.range[0])
    const right = instance.convertToPixel({ xAxisIndex: 0 }, viewport.range[1])
    return { left, width: right - left }
  })
  const { host, chart } = useReportPlot(
    element => build(element, viewport.range),
    (instance, x, y) => click?.(instance, x, y, viewport.range),
  )
  return { host, chart, viewport }
}

export function ReportChart(props: ChartProps) {
  const { data, lines, xKey, spectrumPoint, onPointSelect } = props
  const keys = lines.map(line => line.key).join(",")
  const traces = useMemo(() => reportTraces(data, xKey, keys.split(",")), [data, xKey, keys])
  const wavelength = xKey === "wavelengthNm"
  const bounds = useMemo(() => {
    const series = [...traces.values()]
    return wavelength ? spectrumRange(series.filter(samples => samples.length)) :
      { ...horizontalRange(series, xKey === "time"), peak: undefined }
  }, [traces, wavelength, xKey])
  const { host, viewport } = useReportSurface(traces, bounds,
    (element, range) => options(element, props, traces, range, bounds.peak),
    (instance, xPixel, yPixel, range) => {
      if (!onPointSelect) return
      // Preserve the original row even for repeated currents. The hit radius
      // is in display pixels and is independent of current matching precision.
      let distance = 12 ** 2
      let nearest = -1
      for (const line of lines) {
        if (line.key === "fit") continue
        for (const [x, y, index] of traces.get(line.key)!) {
          if (y === "-" || x < range[0] || x > range[1]) continue
          const [px, py] = instance.convertToPixel({ gridIndex: 0 }, [x, y])
          const d = (xPixel - px) ** 2 + (yPixel - py) ** 2
          if (d < distance) { distance = d; nearest = index }
        }
      }
      if (nearest >= 0) onPointSelect(nearest)
    })
  const focused = viewport.mode === "auto"
  const peak = bounds.peak
  return (
    <div className="report-chart">
      <div className="report-chart-head">
        <span>{props.yLabel}{wavelength && " ×10³"}</span>
        {peak && <span className="report-peak">
          {numberText(spectrumPoint?.peakWavelengthNm ?? peak.x)} nm
          {peak.half && spectrumPoint?.fwhmNm != null && Number.isFinite(spectrumPoint.fwhmNm) &&
            <> · FWHM {numberText(spectrumPoint.fwhmNm)} nm</>}
        </span>}
        {wavelength && viewport.mode !== "full" &&
          <button onClick={() => viewport.choose("full")}>全谱</button>}
        {!focused && <button onClick={() => viewport.choose("auto")}>自适应</button>}
      </div>
      <div ref={viewport.surface} className="report-viewport" onDoubleClick={() => viewport.choose("auto")}>
        <div ref={host} role="img" aria-label={props.ariaLabel} className="report-chart-surface" />
      </div>
    </div>
  )
}
