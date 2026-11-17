import type { DeviceSnapshot } from "@/lib/backend"

export function PowerMeterZeroStatus({ driver, meter, presentation = "text" }: { driver?: string; meter?: DeviceSnapshot; presentation?: "text" | "summary" }) {
  if (driver !== "laserpoint") return null
  const zero = meter?.relativeZero
  const description = "软件相对调零先扣除设备功率基线，再应用功率系数；取消后恢复设备读数。基线仅在本次程序运行中保留。"
  if (presentation === "summary") return <div className="manual-acquisition-status" role="status" title={description}>
    <span>软件相对调零</span><strong>{zero?.enabled ? "已启用" : "未启用"}</strong>
    {zero?.enabled && <span className="manual-acquisition-status__detail">基线 {zero.offsetW} W · 重启清除</span>}
  </div>
  return <p className="text-xs text-muted-foreground" role="status" title={description}>
    {zero?.enabled ? `软件相对调零：已启用 · 基线 ${zero.offsetW} W · 重启清除` : "软件相对调零：未启用"}
  </p>
}
