"use client"

import { AlertCircle, Check, Info, TriangleAlert, X, type LucideIcon } from "lucide-react"
import { AnimatePresence, domAnimation, LazyMotion, m, useReducedMotion } from "motion/react"
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react"
import { createPortal } from "react-dom"

// The notice text, dismissal button and basic transitions remain available
// even if the optional gesture bundle cannot be loaded.
let toastFeatures = domAnimation

export type ToastStatus = "info" | "success" | "warning" | "error"

export type AnimatedToast = {
  id: string
  title: ReactNode
  description?: ReactNode
  status: ToastStatus
}

type AnimatedToastStackProps = {
  toasts: AnimatedToast[]
  disabled?: boolean
  avoidAgingActions?: boolean
  onDismiss: (id: string) => void
}

const statusIcons: Record<ToastStatus, LucideIcon> = {
  info: Info,
  success: Check,
  warning: TriangleAlert,
  error: AlertCircle,
}

const statusClasses: Record<ToastStatus, { border: string; icon: string }> = {
  info: {
    border: "border-[color-mix(in_srgb,var(--app-validation)_40%,transparent)]",
    icon: "bg-[color-mix(in_srgb,var(--app-validation)_12%,transparent)] text-[var(--app-validation)]",
  },
  success: {
    border: "border-[color-mix(in_srgb,var(--app-validation)_40%,transparent)]",
    icon: "bg-[color-mix(in_srgb,var(--app-validation)_12%,transparent)] text-[var(--app-validation)]",
  },
  warning: {
    border: "border-[color-mix(in_srgb,var(--app-warning)_40%,transparent)]",
    icon: "bg-[color-mix(in_srgb,var(--app-warning)_12%,transparent)] text-[var(--app-warning)]",
  },
  error: {
    border: "border-[color-mix(in_srgb,var(--app-danger)_40%,transparent)]",
    icon: "bg-[color-mix(in_srgb,var(--app-danger)_12%,transparent)] text-[var(--app-danger)]",
  },
}

// Keep the normal corner inset unless the stack would cover dialog actions.
function useToastPlacement(avoidAgingActions: boolean) {
  const ref = useRef<HTMLOListElement>(null)
  useLayoutEffect(() => {
    const stack = ref.current
    if (!stack) return
    let footer: HTMLElement | null = null
    const place = () => {
      const actions = footer?.getBoundingClientRect()
      const { left, height } = stack.getBoundingClientRect()
      const inset = parseFloat(getComputedStyle(stack).right)
      const bottom = window.innerHeight - inset
      stack.style.bottom = actions && actions.right > left && actions.bottom > bottom - height && actions.top < bottom
        ? `calc(100dvh - ${actions.top}px + 0.5rem)` : ""
    }
    const resize = new ResizeObserver(place)
    const trackDialog = () => {
      resize.disconnect()
      resize.observe(stack)
      const modal = document.querySelector("[data-arp-modal-root]:not([inert])")
      footer = modal?.querySelector<HTMLElement>(".device-settings-dialog__footer, .status-dialog > :last-child") ?? null
      if (!modal && avoidAgingActions) {
        const actions = document.querySelectorAll<HTMLElement>(".aging-card:not([hidden]) > footer")
        footer = actions[actions.length - 1] ?? null
      }
      if (footer) {
        resize.observe(footer)
        if (footer.parentElement) resize.observe(footer.parentElement)
      }
      place()
    }
    // DialogPortal mounts and removes its layers as direct children of body.
    const portals = new MutationObserver(trackDialog)
    portals.observe(document.body, { childList: true })
    window.addEventListener("resize", place)
    trackDialog()
    return () => {
      resize.disconnect()
      portals.disconnect()
      window.removeEventListener("resize", place)
    }
  }, [avoidAgingActions])
  return ref
}

/**
 * ARP's controlled adaptation of beUI's Animated Toast Stack.  The backend
 * remains the source of notification truth; this component only presents and
 * dismisses its current notification list.
 */
export function AnimatedToastStack({ toasts, disabled = false, avoidAgingActions = false, onDismiss }: AnimatedToastStackProps) {
  const reduce = useReducedMotion()
  const [features, setFeatures] = useState(() => toastFeatures)
  useEffect(() => {
    if (features !== domAnimation) return
    let active = true
    void import("./toast-features").then(module => {
      toastFeatures = module.default
      if (active) setFeatures(toastFeatures)
    }, () => { /* Basic transitions still work offline. */ })
    return () => { active = false }
  }, [features])

  const stack = useToastPlacement(avoidAgingActions)

  // DialogPortal makes #root inert. Keep notices outside it, above the
  // fullscreen coupling view (1000), without making them another modal.
  return createPortal(
    <ol ref={stack} aria-atomic="false" aria-live="polite" className="pointer-events-none fixed bottom-4 right-4 z-[1100] flex w-[min(420px,calc(100vw-2rem))] flex-col gap-2">
      <LazyMotion features={features}>
        <AnimatePresence initial={false} mode="popLayout">
          {toasts.slice(-4).map((toast) => {
            const Icon = statusIcons[toast.status]
            const styles = statusClasses[toast.status]
            const canDismiss = !disabled
            return (
              <m.li
                animate={reduce ? { opacity: 1 } : { opacity: 1, x: 0, scale: 1, filter: "blur(0px)" }}
                className="pointer-events-auto relative will-change-transform"
                drag={canDismiss && !reduce ? "x" : false}
                dragConstraints={{ left: 0, right: 0 }}
                dragElastic={0.18}
                exit={reduce
                  ? { opacity: 0, transition: { type: "tween", duration: 0.1, ease: "easeOut" } }
                  : { opacity: 0, x: 8, scale: 1, filter: "blur(0px)", transition: { type: "tween", duration: 0.18, ease: "easeOut" } }}
                initial={reduce ? { opacity: 0 } : { opacity: 0, x: 20, scale: 0.96, filter: "blur(10px)" }}
                key={toast.id}
                layout
                onDragEnd={(_, info) => {
                  if (canDismiss && (Math.abs(info.offset.x) > 72 || Math.abs(info.velocity.x) > 520)) onDismiss(toast.id)
                }}
                transition={{ type: "spring", stiffness: 420, damping: 34, mass: 0.75 }}
              >
                <div className={`flex items-start gap-3 overflow-hidden rounded-2xl border bg-[color-mix(in_srgb,var(--app-surface-muted)_95%,transparent)] p-3 text-[var(--app-text)] shadow-2xl shadow-black/25 backdrop-blur-xl ${styles.border}`} role={toast.status === "error" ? "alert" : "status"}>
                  <span className={`mt-0.5 inline-flex size-7 shrink-0 items-center justify-center rounded-full ${styles.icon}`}>
                    <Icon className="size-3.5" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-medium leading-5">{toast.title}</p>
                    {toast.description && <p className="mt-0.5 line-clamp-2 text-xs leading-4 text-muted-foreground">{toast.description}</p>}
                  </div>
                  <button aria-label="关闭提示" className="inline-flex size-7 shrink-0 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-[var(--app-hover-soft)] hover:text-foreground disabled:cursor-not-allowed disabled:opacity-45 disabled:hover:bg-transparent disabled:hover:text-muted-foreground" disabled={!canDismiss} onClick={() => onDismiss(toast.id)} type="button">
                    <X className="size-3.5" />
                  </button>
                </div>
              </m.li>
            )
          })}
        </AnimatePresence>
      </LazyMotion>
    </ol>,
    document.body,
  )
}
