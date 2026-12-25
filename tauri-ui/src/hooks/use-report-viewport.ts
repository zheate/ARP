import { useLayoutEffect, useRef, useState } from "react"
import { moveRange, type Range, type Viewport } from "@/lib/report-ranges"

type Selection = "auto" | "full" | Range
type Plot = { left: number; width: number }

/** Zoom around the pointer. Reset a manual window when the source changes,
 * but keep it through resizing and theme changes. */
export function useReportViewport(source: object, bounds: Viewport, plot: (element: HTMLElement) => Plot) {
  const surface = useRef<HTMLDivElement>(null)
  const [selection, setSelection] = useState<{ source: object; value: Selection }>({ source, value: "auto" })
  const mode = selection.source === source ? selection.value : "auto"
  const range = typeof mode === "string" ? bounds[mode] : mode
  const choose = (value: Selection) => setSelection({ source, value })
  const latest = useRef({ range, bounds, plot, choose })
  useLayoutEffect(() => { latest.current = { range, bounds, plot, choose } })
  useLayoutEffect(() => {
    if (!surface.current) return
    const element = surface.current
    let drag: { x: number; initial: Range; width: number } | undefined
    let moved = false
    function wheel(event: WheelEvent) {
      if (event.target instanceof Element && event.target.closest(".report-hover")) return
      if (event.ctrlKey || event.metaKey || !event.deltaY) return
      const { range, bounds: { full }, choose, plot } = latest.current
      const { left, width } = plot(element)
      const fraction = (event.clientX - element.getBoundingClientRect().left - left) / width
      if (fraction < 0 || fraction > 1 || width <= 0) return
      const span = range[1] - range[0]
      const next = Math.min(full[1] - full[0], Math.max((full[1] - full[0]) / 1000, span * (event.deltaY > 0 ? 1.25 : .8)))
      if (next === span) return
      event.preventDefault()
      choose(moveRange(full, range[0] + fraction * (span - next), next))
    }
    function down(event: PointerEvent) {
      moved = false
      if (event.button !== 0) return
      const { range, plot } = latest.current
      drag = { x: event.clientX, initial: range, width: plot(element).width }
    }
    function move(event: PointerEvent) {
      if (!drag || !(event.buttons & 1) || drag.width <= 0) return
      const { bounds: { full }, choose } = latest.current
      const span = drag.initial[1] - drag.initial[0]
      const dx = event.clientX - drag.x
      if (Math.abs(dx) < 4 || span >= full[1] - full[0]) return
      moved = true
      choose(moveRange(full, drag.initial[0] - dx * span / drag.width, span))
    }
    function up() { drag = undefined }
    function click(event: MouseEvent) { if (moved) event.stopPropagation() }
    element.addEventListener("wheel", wheel, { passive: false })
    element.addEventListener("pointerdown", down)
    window.addEventListener("pointermove", move)
    window.addEventListener("pointerup", up)
    window.addEventListener("pointercancel", up)
    element.addEventListener("click", click, true)
    return () => {
      element.removeEventListener("wheel", wheel)
      element.removeEventListener("pointerdown", down)
      window.removeEventListener("pointermove", move)
      window.removeEventListener("pointerup", up)
      window.removeEventListener("pointercancel", up)
      element.removeEventListener("click", click, true)
    }
  }, [source])
  return { surface, range, choose, mode }
}
