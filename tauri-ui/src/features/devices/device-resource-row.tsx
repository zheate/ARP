import { type ReactNode, useRef, useState } from "react"
import { Pencil } from "lucide-react"
import { ControlRow } from "@/components/control-layout"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { DeviceIdentity } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"

export function DeviceResourceRow({ device, row, missing, disabled, run, headerAction, children }: {
  device: "powerMeter" | "powerSupply"
  row?: DeviceIdentity
  missing?: string
  disabled: boolean
  run: RunCommand
  headerAction?: ReactNode
  children: ReactNode
}) {
  const [draft, setDraft] = useState<string | null>(null)
  const [error, setError] = useState("")
  const [saving, setSaving] = useState(false)
  const lock = useRef(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const cancel = () => {
    setError("")
    setDraft(null)
    requestAnimationFrame(() => trigger.current?.focus())
  }
  const save = async () => {
    if (!row || lock.current || disabled || draft === null) return
    const name = draft.trim()
    if (!name && !row.name) return setError("请输入设备名称")
    lock.current = true
    setSaving(true)
    try {
      const saved = await run("device.rename", { device, key: row.key, resource: row.resource, name }, true)
      if (saved) cancel()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      lock.current = false
      setSaving(false)
    }
  }
  const hint = row?.conflict ? "设备身份重复，请核对后重新识别"
    : !row && missing ? "未找到唯一匹配的「" + missing + "」，请核对后重新识别"
    : row?.remembered && row.serial ? "上次选择的设备，请先识别再重命名"
    : row && !row.serial ? (row.port ? "按物理端口绑定" : "仅按串口号绑定") + "，连接前请核对设备"
    : ""
  const rename = <Button ref={trigger} variant={headerAction ? "ghost" : "outline"} type="button"
    disabled={disabled || !row || row.conflict || row.remembered}
    title={!row || row.remembered ? "请先识别并选择设备" : "修改本机显示名称"}
    onClick={() => setDraft(row?.name ?? "")}>{headerAction && <Pencil />}重命名</Button>
  return <>
    {draft === null || !row ? (
      headerAction ? <>
        <div className="device-resource-actions">{headerAction}{rename}</div>
        {children}
      </> : <ControlRow className="device-resource-row">{children}{rename}</ControlRow>
    ) : (
      <div className="grid min-w-0 gap-1.5" onKeyDown={event => {
        if (event.nativeEvent.isComposing) return
        if (event.key === "Escape") {
          event.preventDefault()
          event.stopPropagation()
          if (!lock.current) cancel()
        }
      }}>
        <p className="break-all text-xs text-muted-foreground">{row.kind.toUpperCase()} · {row.resource}{row.serial ? " · SN " + row.serial : row.port && row.kind !== "ch341" ? " · USB " + row.port : ""}</p>
        <ControlRow className="device-resource-row">
          <Input autoFocus aria-label="设备别名" maxLength={24} placeholder="设备别名，最多 24 个字符" value={draft} disabled={saving}
            onFocus={event => event.target.select()}
            onChange={event => { setDraft(event.target.value); setError("") }}
            onKeyDown={event => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing) { event.preventDefault(); void save() }
            }} />
          <Button type="button" disabled={saving} onClick={() => void save()}>{!draft.trim() && row.name ? "恢复默认" : "保存名称"}</Button>
          <Button type="button" variant="outline" disabled={saving} onClick={cancel}>取消</Button>
        </ControlRow>
        {error && <p className="text-xs text-destructive" role="alert">{error}</p>}
      </div>
    )}
    {hint && <p className={row?.conflict || !row ? "text-xs text-destructive" : "text-xs text-muted-foreground"} title={row?.port}>{hint}</p>}
  </>
}
