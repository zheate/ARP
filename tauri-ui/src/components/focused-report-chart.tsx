import { useMemo, type KeyboardEvent, type ReactNode } from "react"
import { ArrowUpRight, ChartNoAxesCombined, Layers } from "lucide-react"
import type { LineSeriesOption } from "echarts/charts"
import {
  DATA_METRICS, finiteNumber, measuredCurrentMatch,
  type DataDetail, type DataMetricKey, type DataPoint, type SpectrumSeries,
} from "@/lib/data-browser"
import { currentPlotData, focusedSpectrumData, measurementTicks, nearestMeasurement, verticalTicks } from "@/lib/focused-plot"
import { compactReading } from "@/lib/report-readings"
import { verticalRange, type Range } from "@/lib/report-ranges"
import type { Sample } from "@/lib/report-traces"
import { reportTooltip, useReportSurface, type ReportPlotOption } from "./report-chart"
import "./focused-report-chart.css"

type Props = {
  details: DataDetail[]
  metricKey: DataMetricKey
  current: number | undefined
  point?: DataPoint
  spectra: (SpectrumSeries | null)[]
  colors: string[]
  labels: string[]
  baselineIndex: number
  spectrumStatus?: string
  pending: boolean
  error: string
  retry: () => void
  select: (currentA: number, rowId?: number) => void
  inspect: (view: "metrics" | "spectrum" | "multiSpectrum" | "evolution") => void
}

type Stops = ReturnType<typeof currentPlotData>["stops"]

function axes(host: HTMLElement, traces: Sample[][], domain: Range, props: Props, stops?: Stops) {
  const styles = getComputedStyle(host)
  const variable = (name: string) => styles.getPropertyValue(name).trim()
  const ink = variable("--db-ink")
  const paper = variable("--db-canvas")
  const colors = props.colors.map(value => value.replace(/^var\((--[\w-]+)\)$/, (_, name) => variable(name)))
  const fontSize = parseFloat(styles.fontSize)
  const fontFamily = styles.fontFamily
  const small = host.clientWidth < 470
  const wavelength = !stops
  const grid = {
    left: small ? 50 : 61, right: small ? 60 : 79, top: wavelength ? 42 : 13, bottom: 39,
    outerBounds: { left: 1, right: small ? 43 : 58, top: 0, bottom: 0 },
  }
  const width = host.clientWidth - grid.left - grid.right
  const { current } = props
  const ticks = stops && measurementTicks(stops, domain, current, width, fontSize)
  const [low, high] = verticalRange(traces, domain, wavelength ? "spectrum" : props.metricKey === "powerW" ? "power" : "metric")
  const count = Math.max(2, Math.min(wavelength ? 4 : 7, Math.floor((host.clientHeight - grid.top - grid.bottom) / (fontSize + 8))))
  const { max, ticks: yTicks } = verticalTicks([low, high], count)
  const axisLabel = { fontSize, fontFamily, color: variable("--app-text-secondary"), margin: small ? 8 : 10, hideOverlap: true }
  const option: ReportPlotOption = {
    animation: false,
    grid, textStyle: { fontFamily },
    xAxis: {
      type: "value", min: domain[0], max: domain[1], splitNumber: 4,
      axisTick: { show: false }, splitLine: { show: false },
      axisLine: { onZero: false, lineStyle: { color: variable("--db-axis") } },
      axisLabel: {
        // measurementTicks already gives priority to the selected label.
        // A second ECharts collision pass would occasionally drop that one.
        ...axisLabel, customValues: ticks, hideOverlap: !ticks,
        showMinLabel: !!ticks || Number.isInteger(domain[0]), showMaxLabel: !!ticks || Number.isInteger(domain[1]),
        formatter: (n: number) => !wavelength && n === current
          ? "{active|" + compactReading(n, 6) + " A}" : compactReading(n, 6),
        rich: { active: {
          color: ink, fontSize, fontWeight: 680, fontFamily,
          backgroundColor: variable("--db-selected-tick"), borderRadius: 4, padding: [3, small ? 3 : 6],
        } },
      },
    },
    yAxis: {
      type: "value", min: low, max,
      axisTick: { show: false, customValues: yTicks }, axisLine: { show: false },
      axisLabel: {
        ...axisLabel, customValues: yTicks, showMinLabel: true, showMaxLabel: true,
        formatter: (n: number) => compactReading(wavelength ? n / 1000 : n, 8),
      },
      splitLine: { showMinLine: false, lineStyle: { type: [2, 3], color: variable("--db-grid") } },
    },
    tooltip: reportTooltip(host, colors, x => String(x) + (wavelength ? " nm · 原始强度" : " A"), wavelength, true),
  }
  return { option, max, ink, paper, colors, fontSize, width }
}

function curve(samples: Sample[], name: string, color: string): LineSeriesOption {
  return {
    type: "line", name, color, data: samples, encode: { x: 0, y: 1 },
    sampling: "none", smooth: false, connectNulls: false, symbol: "circle",
    lineStyle: { width: 2.3, color }, emphasis: { scale: 1.4, lineStyle: { width: 2.3 } },
  }
}

function CurrentPlot(props: Props) {
  const { metricKey, details, point, current, labels, select, inspect } = props
  const metric = DATA_METRICS.find(m => m.key === metricKey)!
  const { traces, stops, endIndex, bounds } = useMemo(() => currentPlotData(details, metricKey), [details, metricKey])
  const { host, viewport, chart } = useReportSurface(traces, bounds, (el, range) => {
    const { option, colors, paper, ink } = axes(el, traces, range, props, stops)
    option.series = traces.map((samples, i): LineSeriesOption => {
      const color = colors[i]
      const selected = details.length === 1 ? point : measuredCurrentMatch(details[i].points, current ?? NaN).item
      const y = selected?.[metricKey]
      return {
        ...curve(samples, labels[i], color),
        showSymbol: true, symbolSize: 6.5,
        itemStyle: { color: paper, borderColor: color, borderWidth: 1.9 },
        markLine: i === 0 && finiteNumber(current) ? {
          silent: true, symbol: "none", precision: -1, label: { show: false },
          lineStyle: { type: [5, 4], width: 1.1, color: ink, opacity: .65 },
          data: [{ xAxis: current }],
        } : undefined,
        markPoint: selected && finiteNumber(y) ? {
          silent: true, symbol: "circle", symbolSize: 12, label: { show: false },
          itemStyle: { color, borderColor: paper, borderWidth: 2 },
          data: [{ name: "已选测点", coord: [selected.currentA, y] }],
        } : undefined,
      }
    })
    return option
  }, (instance, px, py, range) => {
    const left = instance.convertToPixel({ xAxisIndex: 0 }, range[0])
    const right = instance.convertToPixel({ xAxisIndex: 0 }, range[1])
    if (px < left - 14 || px > right + 14) return
    const [x, y] = instance.convertFromPixel({ gridIndex: 0 }, [px, py])
    const hit = nearestMeasurement(stops, range, x, y)
    if (hit) {
      viewport.surface.current?.focus({ preventScroll: true })
      select(hit.currentA, hit.rowId)
    }
  })

  function keyDown(event: KeyboardEvent) {
    if (event.key === "Escape") chart.current?.dispatchAction({ type: "hideTip" })
    if (event.metaKey || event.ctrlKey || event.altKey || !stops.length) return
    const at = stops.findIndex(s => s.rowId != null ? s.rowId === point?.rowId : s.currentA === current)
    const index = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: endIndex }[event.key]
    if (index == null) return
    event.preventDefault()
    event.stopPropagation()
    const next = stops[Math.max(0, Math.min(index, stops.length - 1))]
    if (next.currentA < viewport.range[0] || next.currentA > viewport.range[1]) viewport.choose("auto")
    select(next.currentA, next.rowId)
  }

  const title = metric.label + "与电流"
  return <section className="db-focused-plot db-focused-current">
    <PlotHeading title={title} unit={metric.label + " " + metric.unit} open={() => inspect("metrics")}>
      {viewport.mode !== "auto" && <button onClick={() => viewport.choose("auto")}>自适应</button>}
    </PlotHeading>
    <div ref={viewport.surface} className="db-focused-viewport" tabIndex={0} role="group" aria-label="选择实测电流"
      aria-keyshortcuts="ArrowLeft ArrowRight Home End" onKeyDown={keyDown} onDoubleClick={() => viewport.choose("auto")}>
      <div ref={host} className="db-focused-surface" role="img" aria-label={title + "，已选 " + compactReading(current, 6) + " A"} />
      <span>电流 A</span>
    </div>
  </section>
}

function SpectrumPlot(props: Props) {
  const { spectra, labels, baselineIndex, inspect, current, details, pending, error, retry } = props
  const { traces, bounds } = useMemo(() => focusedSpectrumData(spectra), [spectra])
  const { host, viewport, chart } = useReportSurface(traces, bounds, (el, range) => {
    const { option, colors, ink, max, width, fontSize } = axes(el, traces, range, props)
    const peaks = spectra.map((s, i) => {
      if (!s || !traces[i].length || s.maxIntensity <= 0 || !finiteNumber(s.maxIntensity)
          || !finiteNumber(s.peakWavelengthNm) || s.peakWavelengthNm < range[0] || s.peakWavelengthNm > range[1]) return null
      return s.peakWavelengthNm
    })
    const base = peaks[baselineIndex], second = peaks[1 - baselineIndex]
    const delta = peaks.length === 2 && base != null && second != null ? second - base : null
    option.series = traces.map((samples, i): LineSeriesOption => {
      const color = colors[i], peak = peaks[i], other = peaks[1 - i]
      const marks: NonNullable<NonNullable<LineSeriesOption["markLine"]>["data"]> = []
      if (peak != null) marks.push({ xAxis: peak, lineStyle: { color, type: [4, 4], width: 1 } })
      if (i === baselineIndex && delta != null && delta !== 0 && base != null && second != null) {
        const size = Math.min(7, Math.abs(delta) * width / (range[1] - range[0]) / 3)
        marks.push([{
          coord: [Math.min(base, second), max], symbol: "arrow", symbolSize: size,
          lineStyle: { type: "solid", width: 1, color: ink },
          label: { show: true, position: "middle", formatter: compactReading(delta, 3, true) + " nm", fontSize, color: ink, fontWeight: 650, distance: 7 },
        }, { coord: [Math.max(base, second), max], symbol: "arrow", symbolSize: size }])
      }
      const left = peak != null && (other == null ? peak > (range[0] + range[1]) / 2 : peak < other || (peak === other && i === 0))
      const room = peak == null ? 0 : (left ? peak - range[0] : range[1] - peak) * width / (range[1] - range[0])
      return {
        ...curve(samples, labels[i], color),
        showSymbol: samples.length === 1, areaStyle: { color, opacity: spectra.length <= 2 ? .1 : .04 },
        markLine: { silent: true, symbol: "none", precision: -1, label: { show: false }, data: marks },
        markPoint: peak != null && peaks.length <= 2 && room > 5 * fontSize ? {
          silent: true, symbol: "circle", symbolSize: 1,
          data: [{ name: "峰位", coord: [peak, spectra[i]!.maxIntensity] }],
          label: { show: true, position: left ? "left" : "right", offset: [left ? -6 : 6, -10], color, fontSize, fontWeight: 660, formatter: compactReading(peak) },
        } : undefined,
      }
    })
    return option
  })
  const available = traces.filter(line => line.length).length
  const missing = labels.filter((_, i) => !traces[i]?.length)
  const missingNote = [missing.length ? "无可用光谱：" + missing.join("；") : "", error].filter(Boolean).join("\n")
  const repeat = details.length === 1 && props.spectrumStatus === "重复电流点"
  return <section className="db-focused-plot db-focused-spectrum" aria-busy={pending}>
    <PlotHeading title="光谱" unit="强度 ×10³" open={() => inspect("spectrum")}>
      {!pending && available > 0 && <>
        {missingNote && <span className="db-spectrum-warning" role="status" title={missingNote}>
          {available}/{details.length} 条 · {error ? "部分读取失败" : "部分无匹配"}
        </span>}
        {error && <button title={error} aria-label="重试光谱" onClick={retry}>重试</button>}
        {viewport.mode !== "full" && <button onClick={() => viewport.choose("full")}>全谱</button>}
        {viewport.mode !== "auto" && <button onClick={() => viewport.choose("auto")}>自适应</button>}
      </>}
      {details.length === 1 && <>
        <button title="多电流叠加" aria-label="多电流叠加" onClick={() => inspect("multiSpectrum")}><Layers size={16}/></button>
        <button title="光谱演变" aria-label="光谱演变" onClick={() => inspect("evolution")}><ChartNoAxesCombined size={16}/></button>
      </>}
    </PlotHeading>
    <div ref={viewport.surface} className="db-focused-viewport" hidden={pending || !available}
      onDoubleClick={() => viewport.choose("auto")} onMouseLeave={() => chart.current?.dispatchAction({ type: "hideTip" })}>
      <div ref={host} className="db-focused-surface" role="img" aria-label={compactReading(current, 6) + " A 光谱，" + available + " 条曲线"} />
      <span>波长 nm</span>
    </div>
    {(pending || !available) && <div className="db-plot-status" role="status">
      {pending ? "正在读取光谱…" : error ? <>光谱读取失败：{error}<button onClick={retry}>重试</button></>
        : repeat ? <>同一电流有多条光谱<button onClick={() => inspect("multiSpectrum")}>逐条核对</button></>
        : "此电流无匹配光谱"}
    </div>}
  </section>
}

function PlotHeading({ title, unit, open, children }: { title: string; unit: string; open: () => void; children?: ReactNode }) {
  return <div className="db-focused-heading">
    <h3><button onClick={open} title={"查看" + title + "分析"}>{title}<ArrowUpRight size={15} /></button></h3>
    <div className="db-focused-actions">{children}</div>
    <span>{unit}</span>
  </div>
}

export function FocusedReportPlots(props: Props) {
  return <div className="db-focused-plots">
    <CurrentPlot {...props} />
    <SpectrumPlot {...props} />
  </div>
}
