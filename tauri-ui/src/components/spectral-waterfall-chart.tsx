import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react"
import { useReportViewport } from "@/hooks/use-report-viewport"
import { spectrumRange } from "@/lib/report-ranges"
import { useReportPlot } from "@/components/report-chart"
import type { LineSeriesOption } from "echarts/charts"
import { Activity } from "lucide-react"
import type { SpectrumSeries } from "@/lib/data-browser"
import "./spectral-waterfall-chart.css"

interface SpectralWaterfallChartProps {
  spectra?: SpectrumSeries[] | null
  sn?: string
}

type WaterfallMode = "heatmap" | "ridge"

const CHART_FONT_FAMILY = "ui-monospace, SFMono-Regular, monospace"

// Rendering and hit testing must use the same margins after the font grows.
function chartLayout(canvas: HTMLCanvasElement, series: SpectrumSeries[]) {
  const rect = canvas.getBoundingClientRect()
  const fontSize = Math.max(14, Number.parseFloat(getComputedStyle(canvas).getPropertyValue("--chart-font-size")) || 14)
  const ctx = canvas.getContext("2d")!
  ctx.save()
  ctx.font = `${fontSize}px ${CHART_FONT_FAMILY}`
  const currentWidth = Math.max(...series.map((item) => ctx.measureText(`${item.currentA.toFixed(2)}A`).width), 0)
  ctx.restore()
  const padLeft = Math.ceil(currentWidth) + 20
  const padBottom = fontSize * 2 + 24
  const padTop = fontSize + 12
  const padRight = 36
  return {
    fontSize, padLeft, padBottom, padTop, padRight,
    plotW: Math.max(10, rect.width - padLeft - padRight),
    plotH: Math.max(10, rect.height - padTop - padBottom),
  }
}

// Inferno colormap: 0 (black/dark-blue) -> 0.35 (purple) -> 0.7 (orange-red) -> 1.0 (bright yellow)
function getInfernoColor(t: number): string {
  const clamped = Math.max(0, Math.min(1, t))
  let r: number, g: number, b: number
  if (clamped < 0.25) {
    const f = clamped / 0.25
    r = Math.floor(10 + f * 60)
    g = Math.floor(5 + f * 10)
    b = Math.floor(40 + f * 120)
  } else if (clamped < 0.55) {
    const f = (clamped - 0.25) / 0.3
    r = Math.floor(70 + f * 140)
    g = Math.floor(15 + f * 40)
    b = Math.floor(160 - f * 80)
  } else if (clamped < 0.85) {
    const f = (clamped - 0.55) / 0.3
    r = Math.floor(210 + f * 40)
    g = Math.floor(55 + f * 130)
    b = Math.floor(80 - f * 60)
  } else {
    const f = (clamped - 0.85) / 0.15
    r = Math.min(255, 250 + Math.floor(f * 5))
    g = Math.min(255, Math.floor(185 + f * 70))
    b = Math.min(255, Math.floor(20 + f * 180))
  }
  return `rgb(${r},${g},${b})`
}

function SpectrumRidges({ spectra, domain }: {
  spectra: SpectrumSeries[]
  domain: { minWl: number; maxWl: number; globalMaxInt: number }
}) {
  const { host } = useReportPlot(element => {
    const count = spectra.length
    const gain = Math.max(1, count - 1) * 36 / Math.max(1, element.clientHeight - 120)
    const level = (row: number, raw: number) =>
      row + gain * Math.max(0, Math.min(1, raw / domain.globalMaxInt))
    const series: LineSeriesOption[] = spectra.map((scan, row) => {
      const color = getInfernoColor(.3 + .65 * row / Math.max(1, count - 1))
      return {
        type: "line", z: count - row, name: scan.currentA + " A", showSymbol: false,
        data: scan.wavelengthNm.map((wl, i) => [wl, level(row, scan.intensity[i] ?? 0)]),
        lineStyle: { color, width: 1.8 },
        areaStyle: { origin: row, color, opacity: .23 },
        silent: true, smooth: false, sampling: "none",
      }
    })
    series.push({
      type: "line", z: count + 1, silent: true,
      data: spectra.map((scan, row) => [scan.peakWavelengthNm, level(row, scan.maxIntensity)]),
      lineStyle: { color: "#ffe4ac", type: "dashed", width: 1.3 },
      symbol: "circle", symbolSize: 5, itemStyle: { color: "#fff" },
    })
    return {
      animation: false,
      grid: { top: 22, bottom: 36, left: 14, right: 22, outerBoundsMode: "same" },
      xAxis: {
        type: "value", min: domain.minWl, max: domain.maxWl, name: "波长 (nm)", nameLocation: "center", nameGap: 30,
        nameTextStyle: { color: "#c0c8d5" }, axisLabel: { hideOverlap: true, color: "#c0c8d5" },
        axisLine: { show: false }, axisTick: { show: false }, splitLine: { lineStyle: { color: "#262831" } },
      },
      yAxis: {
        type: "value", min: 0, max: count - 1 + gain, interval: Math.max(1, Math.ceil(count / 10)),
        axisLabel: { color: "#c0c8d5", formatter: (row: number) => spectra[row] ? spectra[row].currentA.toFixed(2) + " A" : "" },
        splitLine: { show: false },
      },
      series,
    }
  })
  return <div ref={host} role="img" aria-label="光谱演化瀑布脊线图" className="h-full w-full" />
}

export const SpectralWaterfallChart = memo(function SpectralWaterfallChart({
  spectra,
}: SpectralWaterfallChartProps) {
  const [mode, setMode] = useState<WaterfallMode>("heatmap")
  const [hoveredData, setHoveredData] = useState<{
    currentA: number
    wavelengthNm: number
    centerWl: number
    intensity: number
    x: number
    y: number
  } | null>(null)

  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const containerRef = useRef<HTMLDivElement | null>(null)
  const tooltipRef = useRef<HTMLDivElement | null>(null)

  // Sort and filter valid series
  const validSeries = useMemo(() => {
    if (!spectra || spectra.length === 0) return []
    return [...spectra]
      .filter((s) => s.wavelengthNm.length > 0 && s.intensity.length > 0)
      .sort((a, b) => a.currentA - b.currentA)
  }, [spectra])

  const bounds = useMemo(() => spectrumRange(validSeries.map(scan =>
    scan.wavelengthNm.map((x, i) => [x, scan.intensity[i]] as const)
  )), [validSeries])
  const viewport = useReportViewport(validSeries, bounds, element => {
    if (!canvasRef.current) return { left: 0, width: element.clientWidth }
    const { padLeft, plotW } = chartLayout(canvasRef.current, validSeries)
    return { left: padLeft, width: plotW }
  })
  const domain = useMemo(() => ({
    minWl: viewport.range[0], maxWl: viewport.range[1], globalMaxInt: bounds.maximum,
  }), [viewport.range, bounds])

  // Key physical metrics: Center Wavelength (λc) Drift, Least-Squares Linear Fit, Slope dλc/dI, and R²
  const physicsMetrics = useMemo(() => {
    if (validSeries.length < 2) return null
    const first = validSeries[0]
    const last = validSeries[validSeries.length - 1]
    if (!first || !last) return null

    const n = validSeries.length
    let sumI = 0
    let sumWl = 0
    for (const s of validSeries) {
      sumI += s.currentA
      sumWl += s.peakWavelengthNm
    }
    const meanI = sumI / n
    const meanWl = sumWl / n

    let sII = 0
    let sIWl = 0
    let sWlWl = 0
    for (const s of validSeries) {
      const dI = s.currentA - meanI
      const dWl = s.peakWavelengthNm - meanWl
      sII += dI * dI
      sIWl += dI * dWl
      sWlWl += dWl * dWl
    }

    const slope = sII > 1e-6 ? sIWl / sII : 0
    const r2 = sII > 1e-6 && sWlWl > 1e-6 ? Math.min(1, Math.max(0, (sIWl * sIWl) / (sII * sWlWl))) : 1
    const deltaWl = last.peakWavelengthNm - first.peakWavelengthNm
    const deltaCurrentA = last.currentA - first.currentA

    return {
      firstCurrentA: first.currentA,
      lastCurrentA: last.currentA,
      deltaWl,
      deltaCurrentA,
      slope,
      r2,
      maxIntensity: domain.globalMaxInt,
    }
  }, [validSeries, domain.globalMaxInt])

  // Canvas render function
  const renderCanvas = useCallback(() => {
    const canvas = canvasRef.current
    if (!canvas || validSeries.length === 0) return
    const ctx = canvas.getContext("2d")
    if (!ctx) return

    const dpr = window.devicePixelRatio || 1
    const rect = canvas.getBoundingClientRect()
    if (canvas.width !== Math.floor(rect.width * dpr) || canvas.height !== Math.floor(rect.height * dpr)) {
      canvas.width = Math.floor(rect.width * dpr)
      canvas.height = Math.floor(rect.height * dpr)
    }

    ctx.save()
    ctx.scale(dpr, dpr)
    const w = rect.width
    const h = rect.height
    ctx.clearRect(0, 0, w, h)

    const { fontSize, padLeft, padTop, plotW, plotH } = chartLayout(canvas, validSeries)

    // Dark plot background
    ctx.fillStyle = "#0c0d10"
    ctx.fillRect(padLeft, padTop, plotW, plotH)

    const minWl = domain.minWl
    const maxWl = domain.maxWl
    const wlSpan = Math.max(0.001, maxWl - minWl)
    const maxInt = domain.globalMaxInt

    // Draw X-axis ticks (Wavelength)
    ctx.fillStyle = "#b1b6c0"
    ctx.font = `${fontSize}px ${CHART_FONT_FAMILY}`
    ctx.textAlign = "center"

    const tickCount = Math.max(2, Math.min(8, Math.floor(plotW / (fontSize * 6))))
    const wlStep = wlSpan / (tickCount - 1)
    for (let i = 0; i < tickCount; i++) {
      const wlVal = minWl + i * wlStep
      const x = padLeft + ((wlVal - minWl) / wlSpan) * plotW
      ctx.fillText(`${wlVal.toFixed(wlSpan < 1 ? 3 : wlSpan < 5 ? 2 : 1)}`, x, padTop + plotH + fontSize + 8)
      ctx.strokeStyle = "rgba(255, 255, 255, 0.07)"
      ctx.lineWidth = 1
      ctx.beginPath()
      ctx.moveTo(x, padTop)
      ctx.lineTo(x, padTop + plotH)
      ctx.stroke()
    }
    ctx.fillText("中心波长 λ (nm)", padLeft + plotW / 2, padTop + plotH + fontSize * 2 + 16)

    // --- 2D HEATMAP ---
    const rowCount = validSeries.length
    const rowH = plotH / rowCount

    // Y-axis ticks (Current)
    ctx.textAlign = "right"
    validSeries.forEach((series, idx) => {
      const yCenter = padTop + plotH - (idx + 0.5) * rowH
      // Show tick label on every few rows to prevent overlapping
      if (rowCount <= 10 || idx === 0 || idx === rowCount - 1 || idx % Math.ceil(rowCount / 8) === 0) {
        ctx.fillStyle = "#b1b6c0"
        ctx.fillText(`${series.currentA.toFixed(2)}A`, padLeft - 8, yCenter + 4)
        ctx.strokeStyle = "rgba(255, 255, 255, 0.05)"
        ctx.beginPath()
        ctx.moveTo(padLeft, yCenter)
        ctx.lineTo(padLeft + plotW, yCenter)
        ctx.stroke()
      }

      // Render heatmap row
      const wls = series.wavelengthNm
      const ints = series.intensity
      const pointCount = wls.length
      if (pointCount < 2) return

      const yTop = padTop + plotH - (idx + 1) * rowH
      const cellH = rowH + 0.5

      // Draw discrete cells across visible range
      for (let i = 0; i < pointCount; i++) {
        const wl = wls[i]
        if (!Number.isFinite(wl) || !Number.isFinite(ints[i])) continue
        // Each sample owns the band between the adjacent midpoints, also
        // for descending wavelength grids or a zoomed view between samples.
        const edgeA = i ? (wl + wls[i - 1]) / 2 : wl
        const edgeB = i + 1 < pointCount ? (wl + wls[i + 1]) / 2 : wl
        const lo = Math.max(minWl, Math.min(edgeA, edgeB))
        const hi = Math.min(maxWl, Math.max(edgeA, edgeB))
        if (hi < lo) continue
        const cellX = padLeft + ((lo - minWl) / wlSpan) * plotW
        const cellW = Math.max(1, (hi - lo) / wlSpan * plotW + .5)

        const norm = Math.max(0, Math.min(1, (ints[i] ?? 0) / maxInt))
        ctx.fillStyle = getInfernoColor(norm)
        ctx.fillRect(cellX, yTop, Math.min(cellW, padLeft + plotW - cellX), cellH)
      }
    })

    // Initial Center Wavelength baseline reference line (λc初值)
    const initialPeakWl = validSeries[0]?.peakWavelengthNm
    if (initialPeakWl && initialPeakWl >= minWl && initialPeakWl <= maxWl) {
      const initX = padLeft + ((initialPeakWl - minWl) / wlSpan) * plotW
      ctx.strokeStyle = "rgba(148, 163, 184, 0.45)"
      ctx.lineWidth = 1
      ctx.setLineDash([2, 4])
      ctx.beginPath()
      ctx.moveTo(initX, padTop)
      ctx.lineTo(initX, padTop + plotH)
      ctx.stroke()
      ctx.setLineDash([])

      ctx.fillStyle = "#b1b6c0"
      ctx.font = `${fontSize}px ${CHART_FONT_FAMILY}`
      ctx.textAlign = "left"
      const initialLabel = `λc初值: ${initialPeakWl.toFixed(2)} nm`
      const labelX = Math.max(padLeft, Math.min(initX + 4, padLeft + plotW - ctx.measureText(initialLabel).width))
      ctx.fillText(initialLabel, labelX, padTop - 8)
    }

    ctx.save()
    ctx.beginPath()
    ctx.rect(padLeft, padTop, plotW, plotH)
    ctx.clip()
    // Center wavelength drift trajectory connecting peaks
    ctx.strokeStyle = "rgba(255, 255, 255, 0.7)"
    ctx.lineWidth = 1.5
    ctx.setLineDash([3, 3])
    ctx.beginPath()
    validSeries.forEach((series, idx) => {
      const px = padLeft + ((series.peakWavelengthNm - minWl) / wlSpan) * plotW
      const py = padTop + plotH - (idx + 0.5) * rowH
      if (idx === 0) ctx.moveTo(px, py)
      else ctx.lineTo(px, py)
    })
    ctx.stroke()
    ctx.setLineDash([])

    // Draw small circle on each center wavelength peak
    ctx.fillStyle = "#ffffff"
    validSeries.forEach((series, idx) => {
      const px = padLeft + ((series.peakWavelengthNm - minWl) / wlSpan) * plotW
      const py = padTop + plotH - (idx + 0.5) * rowH
      if (px >= padLeft && px <= padLeft + plotW) {
        ctx.beginPath()
        ctx.arc(px, py, 2.5, 0, Math.PI * 2)
        ctx.fill()
      }
    })

    ctx.restore()
    // Border
    ctx.strokeStyle = "rgba(255, 255, 255, 0.15)"
    ctx.lineWidth = 1
    ctx.strokeRect(padLeft, padTop, plotW, plotH)

    ctx.restore()
  }, [domain, mode, validSeries])

  // Mouse inspector handler
  const handleMouseMove = useCallback((event: React.MouseEvent<HTMLCanvasElement>) => {
    if (mode !== "heatmap" || validSeries.length === 0) {
      setHoveredData(null)
      return
    }
    const canvas = canvasRef.current
    if (!canvas) return
    const rect = canvas.getBoundingClientRect()
    const x = event.clientX - rect.left
    const y = event.clientY - rect.top

    const { padLeft, padTop, plotW, plotH } = chartLayout(canvas, validSeries)

    if (x >= padLeft && x <= padLeft + plotW && y >= padTop && y <= padTop + plotH) {
      const rowCount = validSeries.length
      const rowH = plotH / rowCount
      const rowIdx = Math.floor((padTop + plotH - y) / rowH)
      const clampedIdx = Math.max(0, Math.min(rowCount - 1, rowIdx))
      const series = validSeries[clampedIdx]
      if (!series) return

      const wlSpan = domain.maxWl - domain.minWl
      const wl = domain.minWl + ((x - padLeft) / plotW) * wlSpan

      // Find closest intensity in series
      let closestInt = 0
      let minDiff = Infinity
      for (let i = 0; i < series.wavelengthNm.length; i++) {
        const curWl = series.wavelengthNm[i] ?? 0
        const diff = Math.abs(curWl - wl)
        if (diff < minDiff) {
          minDiff = diff
          closestInt = series.intensity[i] ?? 0
        }
      }

      setHoveredData({
        currentA: series.currentA,
        wavelengthNm: wl,
        centerWl: series.peakWavelengthNm,
        intensity: closestInt,
        x,
        y,
      })
    } else {
      setHoveredData(null)
    }
  }, [domain, mode, validSeries])

  useEffect(() => {
    setHoveredData(null)
    renderCanvas()
  }, [renderCanvas])

  useLayoutEffect(() => {
    const tooltip = tooltipRef.current
    const canvas = canvasRef.current
    if (!tooltip || !canvas || !hoveredData) return
    const { width, height } = tooltip.getBoundingClientRect()
    const x = hoveredData.x + width + 12 < canvas.clientWidth
      ? hoveredData.x + 12 : hoveredData.x - width - 12
    tooltip.style.left = `${Math.max(8, Math.min(x, canvas.clientWidth - width - 8))}px`
    tooltip.style.top = `${Math.max(8, Math.min(hoveredData.y - height / 2, canvas.clientHeight - height - 8))}px`
  }, [hoveredData])

  // Detail expansion changes the canvas width without a window resize.
  useEffect(() => {
    const handleResize = () => renderCanvas()
    const observer = new ResizeObserver(handleResize)
    if (canvasRef.current) observer.observe(canvasRef.current)
    window.addEventListener("resize", handleResize)
    return () => {
      observer.disconnect()
      window.removeEventListener("resize", handleResize)
    }
  }, [renderCanvas])

  if (validSeries.length === 0) {
    return (
      <div className="spectral-waterfall db-empty p-8 text-center border border-dashed border-border rounded-xl bg-card/40 my-4">
        <Activity size={32} className="mx-auto text-muted-foreground/60 mb-2" />
        <h4 className="sw-title font-semibold text-foreground">此记录未包含完整光谱数据</h4>
      </div>
    )
  }

  return (
    <div className="spectral-waterfall space-y-3" ref={containerRef}>
      {/* Top Toolbar */}
      <div className="sw-toolbar flex flex-wrap items-center justify-between gap-3 bg-card border border-border px-3 py-3 rounded-lg">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <Activity size={16} className="text-primary" />
          <span className="sw-title font-medium text-foreground">光谱演化瀑布图</span>
        </div>

        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {/* Zoom toggle */}
          <div className="inline-flex rounded-md border border-border bg-muted/30 p-0.5 sw-controls">
            <button
              type="button"
              className={`px-2 py-1 rounded font-medium transition-all ${
                viewport.mode === "auto"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground"
              }`}
              onClick={() => viewport.choose("auto")}
              title="聚焦在中心波长与边模漂移核心区域"
            >
              主模聚焦
            </button>
            <button
              type="button"
              className={`px-2 py-1 rounded font-medium transition-all ${
                viewport.mode === "full"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground"
              }`}
              onClick={() => viewport.choose("full")}
              title="展开查看全波段光谱"
            >
              全波段
            </button>
          </div>

          {/* Mode Switcher */}
          <div className="inline-flex rounded-md border border-border bg-muted/30 p-0.5 sw-controls">
            <button
              type="button"
              className={`px-2.5 py-1 rounded font-medium transition-all ${
                mode === "heatmap"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground"
              }`}
              onClick={() => setMode("heatmap")}
            >
              2D 热力图
            </button>
            <button
              type="button"
              className={`px-2.5 py-1 rounded font-medium transition-all ${
                mode === "ridge"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground"
              }`}
              onClick={() => setMode("ridge")}
            >
              3D 瀑布脊线
            </button>
          </div>
        </div>
      </div>

      {/* Shared wavelength bounds and normalization for both views. */}
      <div ref={viewport.surface} onDoubleClick={() => viewport.choose("auto")} className="sw-plot relative bg-[#0c0d10] border border-border rounded-xl overflow-hidden shadow-inner">
        {mode === "ridge" ? <SpectrumRidges spectra={validSeries} domain={domain} /> : <canvas
          ref={canvasRef}
          role="img"
          aria-label="光谱演化热力图"
          className="w-full h-full block cursor-crosshair"
          onMouseMove={handleMouseMove}
          onMouseLeave={() => setHoveredData(null)}
        />}

        {/* Hover Inspector Tooltip */}
        {mode === "heatmap" && hoveredData && (
          <div
            className="sw-tooltip absolute pointer-events-none bg-zinc-950/95 border border-zinc-700/90 text-zinc-100 px-3 py-2 rounded-md shadow-xl font-mono z-10"
            ref={tooltipRef}
            role="tooltip"
          >
            <div>电流: <span className="text-amber-400 font-semibold">{hoveredData.currentA.toFixed(2)} A</span></div>
            <div>中心波长 (λc): <span className="text-cyan-400 font-semibold">{hoveredData.centerWl.toFixed(2)} nm</span></div>
            <div>光标波长: <span className="text-zinc-400">{hoveredData.wavelengthNm.toFixed(2)} nm</span></div>
            <div>光强: <span className="text-emerald-400 font-semibold">{Math.round(hoveredData.intensity).toLocaleString()} cts</span></div>
          </div>
        )}
      </div>

      {/* Physical Analysis Metric Cards */}
      {physicsMetrics && (
        <div className="sw-metrics">
          <div className="sw-metric bg-card border border-border rounded-lg">
            <span className="text-muted-foreground block sw-caption">中心波长漂移量 Δλc</span>
            <strong className="sw-metric-value font-mono text-cyan-400 mt-0.5 block">
              {physicsMetrics.deltaWl >= 0 ? "+" : ""}{physicsMetrics.deltaWl.toFixed(3)} <small className="sw-caption text-muted-foreground font-normal">nm</small>
            </strong>
          </div>

          <div className="sw-metric bg-card border border-border rounded-lg">
            <span className="text-muted-foreground block sw-caption">中心波长温漂斜率 dλc/dI</span>
            <strong className="sw-metric-value font-mono text-amber-400 mt-0.5 block">
              {physicsMetrics.slope >= 0 ? "+" : ""}{physicsMetrics.slope.toFixed(3)} <small className="sw-caption text-muted-foreground font-normal">nm/A</small>
            </strong>
          </div>

          <div className="sw-metric bg-card border border-border rounded-lg">
            <span className="text-muted-foreground block sw-caption">测试电流覆盖区间</span>
            <strong className="sw-metric-value font-mono text-foreground mt-0.5 block">
              {physicsMetrics.firstCurrentA.toFixed(2)} ~ {physicsMetrics.lastCurrentA.toFixed(2)} <small className="sw-caption text-muted-foreground font-normal">A</small>
            </strong>
          </div>

          <div className="sw-metric bg-card border border-border rounded-lg">
            <span className="text-muted-foreground block sw-caption">全场最高峰值光强</span>
            <strong className="sw-metric-value font-mono text-emerald-400 mt-0.5 block">
              {Math.round(physicsMetrics.maxIntensity).toLocaleString()} <small className="sw-caption text-muted-foreground font-normal">cts</small>
            </strong>
          </div>
        </div>
      )}
    </div>
  )
})
