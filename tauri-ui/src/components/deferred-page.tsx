import { Component, memo, useEffect, useState, type ComponentType, type ReactNode } from "react"
import { Button } from "@/components/ui/button"

class PageBoundary extends Component<{ children: ReactNode; onRetry: () => void; actions?: ReactNode }, { failed: boolean }> {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }
  render() {
    return this.state.failed ? (
      <div className="page-load-state" role="alert">
        <p>页面暂时无法显示，请重试。</p>
        <Button onClick={this.props.onRetry} variant="outline">重试加载</Button>
        {this.props.actions}
      </div>
    ) : this.props.children
  }
}

/** Each page keeps its own loading/error boundary; device controls stay available. */
type PageModule = { source: string; exportName: string }
type Manifest = Record<string, { file: string; css?: string[]; imports?: string[] }>

async function retryPage<Props extends object>({ source, exportName }: PageModule): Promise<{ default: ComponentType<Props> }> {
  let file = source
  if (import.meta.env.PROD) {
    const response = await fetch(new URL("asset-manifest.json", document.baseURI))
    if (!response.ok) throw new Error("无法读取页面资源清单")
    const manifest: Manifest = await response.json()
    const entry = manifest[source]
    if (!entry) throw new Error("页面资源不存在")
    file = entry.file
    const css = new Set<string>()
    const visited = new Set<string>()
    const collect = (key: string) => {
      if (visited.has(key)) return
      visited.add(key)
      manifest[key]?.css?.forEach((file) => css.add(file))
      manifest[key]?.imports?.forEach(collect)
    }
    collect(source)
    await Promise.all([...css].map((file) => new Promise<void>((resolve, reject) => {
      const url = new URL(file, document.baseURI).href
      if ([...document.querySelectorAll<HTMLLinkElement>('link[rel="stylesheet"]')].some((link) => link.href === url && link.sheet)) { resolve(); return }
      const link = document.createElement("link")
      link.rel = "stylesheet"
      link.href = url
      link.onload = () => resolve()
      link.onerror = () => { link.remove(); reject(new Error("无法加载页面样式")) }
      document.head.append(link)
    })))
  }
  // A rejected dynamic import can remain cached by the WebView. Use the same
  // built asset with a fresh URL; shared imports still resolve to their original modules.
  const url = new URL(file, document.baseURI)
  url.searchParams.set("pageRetry", crypto.randomUUID())
  const module = await import(/* @vite-ignore */ url.href)
  if (!module[exportName]) throw new Error("页面资源版本不匹配")
  return { default: module[exportName] as ComponentType<Props> }
}

// Navigation intent and rendering share one import (including its CSS).
// A resolved module mounts synchronously, even on its first visit. Do not
// suspend the surrounding workbench or hold a stale page during navigation.
export function deferredPage<Props extends object>(
  load: () => Promise<{ default: ComponentType<Props> }>,
  module: PageModule,
  pendingActions?: (props: Props) => ReactNode,
) {
  let ready: ComponentType<Props> | undefined
  let pending: ReturnType<typeof load> | undefined

  function preload(retry = false) {
    if (!pending || retry) {
      const task = retry ? retryPage<Props>(module) : load()
      pending = task
      void task.then(result => {
        if (pending === task) ready = result.default
      }, () => { /* Report failure only when the operator opens this page. */ })
    }
    return pending
  }

  const Page = memo(function DeferredPage(props: Props) {
    const [component, setComponent] = useState(() => ready)
    const [failed, setFailed] = useState(false)
    const [attempt, setAttempt] = useState(0)
    useEffect(() => {
      if (component) return
      let active = true
      void preload().then(
        result => { if (active) setComponent(() => result.default) },
        () => { if (active) setFailed(true) },
      )
      return () => { active = false }
    }, [component, attempt])

    const retry = () => {
      ready = undefined
      void preload(true)
      setComponent(undefined)
      setFailed(false)
      setAttempt(n => n + 1)
    }
    const Loaded = component
    if (!Loaded) return (
      <div className="page-load-state" role={failed ? "alert" : "status"}>
        {failed ? <><p>页面暂时无法显示，请重试。</p><Button onClick={retry} variant="outline">重试加载</Button></> : "正在打开页面…"}
        {pendingActions?.(props)}
      </div>
    )
    return <PageBoundary key={attempt} onRetry={retry} actions={pendingActions?.(props)}><Loaded {...props} /></PageBoundary>
  })

  return Object.assign(Page, { preload: () => preload() })
}
