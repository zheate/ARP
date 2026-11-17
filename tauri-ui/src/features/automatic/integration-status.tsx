import { memo } from "react"
import type { BackendSnapshot } from "@/lib/backend"

type Integration = NonNullable<BackendSnapshot["automaticTest"]["integration"]>

const STAGES: Record<Integration["stage"], string> = {
  waiting: "等待测试",
  waiting_power: "等待功率稳定",
  waiting_center: "等待中心稳定",
  adjusting: "调整中",
  locked: "固定采集",
  failed: "调整失败",
  paused: "已暂停",
  completed: "末点已完成",
  stopped: "已结束",
}

export const AutomaticIntegrationStatus = memo(function AutomaticIntegrationStatus({ integration }: { integration: Integration }) {
  const hasPeak = integration.peakPercent !== null && Number.isFinite(integration.peakPercent)
  const tone = integration.stage === "failed" ? "danger" : !hasPeak ? "muted" : integration.inRange ? "success" : "warning"
  const verdict = !hasPeak ? "待采样" : integration.inRange ? "已达标" : "未达标"
  return (
    <div className="integration-status" aria-label="自动积分状态" role="group" data-tone={tone}>
      <span className="integration-status__phase">自动积分<span>{STAGES[integration.stage]}{integration.stage === "adjusting" ? ` · 第 ${integration.adjustmentCount} 次` : ""}</span></span>
      <span className="integration-status__reading">积分时间<strong>{integration.integrationTimeUs.toLocaleString("en-US")}<small>μs</small></strong></span>
      <span className="integration-status__reading">峰值占比<strong>{hasPeak ? integration.peakPercent!.toFixed(2) : "—"}<small>%</small></strong></span>
      <span className="integration-status__verdict">{verdict}<small>目标 {integration.targetLowPercent}%～{integration.targetHighPercent}%</small></span>
    </div>
  )
})
