import { isAgingScript } from "./aging.ts"
import type { AppConfiguration, AutomaticReadinessBlocker, BackendSnapshot, DeviceSnapshot, SafetyShutdownResult } from "./backend"

type Automatic = BackendSnapshot["automaticTest"]

export function automaticStartPresentation(auto: Automatic | undefined, config: Pick<AppConfiguration, "sn" | "outputDir"> & Partial<Pick<AppConfiguration, "selectedScriptId">>) {
  if (!auto) return { canStart: false, messages: [] as string[] }

  // automatic.start submits the current form before the backend checks readiness.
  // Aging ignores a previously running spectrum preview, including its first frame.
  const isFormBlocker = (blocker: AutomaticReadinessBlocker) => blocker.code === "missing_sn" || blocker.code === "missing_output_dir"
    || (config.selectedScriptId === "timed-aging" && ["spectrum_pending", "invalid_pib_band"].includes(blocker.code))
  const backendBlockers = auto.readiness?.blockers
  const messages = [
    ...(!config.sn.trim() ? ["请填写产品 SN"] : []),
    ...(!config.outputDir.trim() ? ["请选择测试数据输出目录"] : []),
    ...(backendBlockers
      ? backendBlockers.filter((blocker) => !isFormBlocker(blocker)).map((blocker) => blocker.message)
      : auto.settingsError ? [auto.settingsError] : []),
  ]
  const canSubmit = auto.canStart === true || Boolean(backendBlockers?.some(isFormBlocker))
  return {
    canStart: canSubmit && ["idle", "completed"].includes(auto.state) && !auto.canEnd && messages.length === 0,
    messages,
  }
}

export function automaticPhase(auto: Automatic | undefined, shutdown: SafetyShutdownResult | undefined) {
  const labels = ["准备", "升流", "稳定", "记录", "完成"]
  const state = auto?.state ?? "idle"
  let activeIndex = 0
  let tone: "normal" | "success" | "warning" | "danger" = "normal"
  let complete = false
  if (state === "setting_current") {
    activeIndex = 1
    if (auto?.stability?.advanceReview) labels[1] = "复核"
  }
  if (state === "waiting_stable") activeIndex = 2
  if (["waiting_voltage", "saving_point"].includes(state)) activeIndex = 3
  if (state === "waiting_voltage" && (auto?.stability?.holdRequiredS ?? 0) > 0) labels[3] = "保持"
  if (state === "waiting_voltage" && (auto?.currentDwellS ?? 0) > 0) labels[3] = "停留"
  if (state === "waiting_voltage" && isAgingScript(auto?.runContext?.selectedScriptId)) labels[3] = "老化"
  if (state === "paused") {
    activeIndex = 2
    labels[2] = "已暂停"
    tone = "warning"
  }
  if (state === "ramping_down") {
    activeIndex = 4
    labels[4] = "下电中"
    tone = "warning"
  }
  if (state === "completed") {
    activeIndex = 4
    complete = auto?.terminalOutcome === "succeeded" && shutdown?.confirmed === true
    const uncertain = !shutdown?.confirmed || auto?.terminalOutcome === "shutdown_unconfirmed"
    tone = complete ? "success" : uncertain || auto?.terminalOutcome === "aborted_shutdown_confirmed" ? "danger" : "warning"
    labels[4] = complete ? "完成" : uncertain ? "下电待确认" : auto?.terminalOutcome === "stopped_shutdown_confirmed" ? "提前结束" : "异常结束"
  }
  const total = auto?.agingRecordCount ?? auto?.currents?.length ?? 0
  const recorded = Math.max(0, Math.min(total, auto?.savedPointCount ?? 0))
  const point = auto?.agingRecordCount != null ? recorded : state === "completed" ? recorded : state === "idle" ? 0 : Math.max(0, Math.min(total, (auto?.currentIndex ?? -1) + 1))
  // Only a phase transition that is actually underway may animate. An idle or finished run
  // must stay still, and a pause is waiting on the operator rather than progressing.
  const live = !["idle", "paused", "completed"].includes(state)
  // A dwell is the only phase with a real denominator, so its fraction is actual progress rather
  // than a guess. The backend reports this number only while a hold is genuinely running, and
  // quantizes it to whole seconds, so it steps once per second instead of streaming a clock.
  const dwellElapsedS = auto?.currentDwellElapsedS
  const dwellS = auto?.currentDwellS ?? 0
  const dwell = live && typeof dwellElapsedS === "number" && Number.isFinite(dwellElapsedS) && Number.isFinite(dwellS) && dwellS > 0
    ? Math.max(0, Math.min(1, dwellElapsedS / dwellS))
    : null
  return { labels, activeIndex, complete, dwell, live, tone, terminal: state === "completed", point, total }
}

export function automaticRunProgress(auto: Automatic | undefined, shutdown?: SafetyShutdownResult, agingCount?: number) {
  const phase = automaticPhase(auto, shutdown)
  const state = auto?.state ?? "idle"
  const stages: Record<string, string> = {
    idle: "未开始", starting: "准备测试", setting_current: "施加电流",
    waiting_stable: "等待稳定", waiting_voltage: "保持中", saving_point: "记录测试点",
    paused: "已暂停", ramping_down: "安全下电中",
  }
  let stage = stages[state] ?? "等待状态"
  const review = state === "setting_current" ? auto?.stability?.advanceReview : undefined
  if (review) stage = "升流前复核"
  if (state === "waiting_stable" && auto?.stability?.powerStable && auto.stability.wavelengthRequired && !auto.stability.wavelengthStable) stage = "等待波长稳定"
  if (state === "waiting_stable" && ["adjusting", "waiting_center"].includes(auto?.integration?.stage ?? "")) stage = "自动积分中"
  if (state === "waiting_voltage" && phase.dwell !== null) stage = "停留中"
  if (state === "waiting_voltage" && auto?.stability?.holdPaused) stage = "保持计时暂停"
  if (state === "waiting_voltage" && isAgingScript(auto?.runContext?.selectedScriptId)) stage = "老化中"
  if (state === "completed") stage = phase.labels[phase.activeIndex]
  const recorded = Math.max(0, auto?.savedPointCount ?? 0)
  return {
    point: phase.terminal ? "本轮已结束"
      : agingCount != null ? "共 " + agingCount + " 点"
      : state === "idle" ? (phase.total ? `待测 ${phase.total} 点` : "待机")
      : phase.total ? `第 ${phase.point} / ${phase.total} 点` : "测试进行中",
    stage,
    recorded: `已记录 ${recorded} 点`,
    elapsed: formatTestDuration(auto?.elapsedS),
    detail: review ? automaticStabilityPresentation(auto).detail : auto?.detail || stage,
    tone: phase.tone,
  }
}

export function powerStabilityPresentation(meter: DeviceSnapshot | undefined) {
  const available = meter?.running !== false && meter?.connected !== false
    && meter?.quality === "live" && typeof meter.powerW === "number" && Number.isFinite(meter.powerW)
  if (!available) {
    const label = meter?.running === false ? "采集已停止"
      : meter?.quality === "stale" ? "采样中断"
      : meter?.quality === "saturated" ? "读数饱和" : "等待采样"
    return { label, time: "—", tone: "muted" }
  }
  if (meter?.stable !== true) {
    const time = meter?.confirmationRequiredS ? `${(meter.confirmationS ?? 0).toFixed(1)} / ${meter.confirmationRequiredS.toFixed(1)} 秒` : "—"
    return { label: meter?.confirmationS ? "判稳中" : "未稳定", time, tone: "warning" }
  }
  const elapsed = meter.stableElapsedS
  const time = typeof elapsed === "number" && Number.isFinite(elapsed) && elapsed >= 0
    ? `持续 ${Math.floor(elapsed)} s` : "待更新"
  return { label: "已稳定", time, tone: "success" }
}

export function automaticStabilityPresentation(auto: Automatic | undefined, meter?: DeviceSnapshot) {
  const stability = auto?.stability
  const state = auto?.state ?? "idle"
  const result = (label: string, tone = "normal", time = "—", detail = "功率连续确认时间") => ({ label, tone, time, detail })
  if (state === "idle") return result("未开始")
  if (auto?.runContext?.selectedScriptId === "timed-aging" && auto.state === "waiting_voltage") {
    return result("老化中", "normal", formatTestDuration(auto.currentDwellElapsedS), auto.detail || "按计划记录功率")
  }
  if (isAgingScript(auto?.runContext?.selectedScriptId)) return result("定时老化", "normal", "—", "老化测试按设定时长运行")
  if (!stability) {
    const live = meter?.quality === "live" && meter.running !== false
    return result(live ? meter.stable ? "已稳定" : "未稳定" : "等待采样", live ? meter.stable ? "success" : "warning" : "normal", "—", "当前后端未提供判稳累计时间。")
  }

  const review = state === "setting_current" ? stability.advanceReview : undefined
  if (review) {
    const { phase, fromA, toA, elapsedS, requiredS } = review
    const labels = {
      interval: "等待指令间隔", swing: "波动复核", drift: "漂移复核", jump: "突跳复核",
      noise: "功率复核", interrupted: "复核中断", ready: "复核通过",
    }
    const route = `${fromA} → ${toA} A`
    const status = phase === "interrupted" ? "采样中断，禁止升流"
      : phase === "ready" ? "复核通过，等待升流"
      : phase === "swing" ? "等待最新功率窗口合格，正常往返波动无需额外计时"
      : phase === "interval" ? "等待电源指令间隔结束" : "等待功率重新稳定后升流"
    const time = requiredS != null ? `${elapsedS.toFixed(1)} / ${requiredS.toFixed(1)} 秒`
      : phase === "swing" ? `已等 ${elapsedS.toFixed(1)} 秒` : ""
    const tone = phase === "ready" ? "success" : phase === "interval" ? "normal" : "warning"
    return result(`${labels[phase]} · ${route}`, tone, time, `${route}，${status}`)
  }
  const preparing = ["starting", "setting_current"].includes(state)
  const sampling = ["waiting_stable", "waiting_voltage"].includes(state)
  const usable = stability.hasReading && (!sampling || stability.quality === "live") && !preparing
  const waitingForPower = usable && !stability.powerStable
  const { elapsedS, requiredS } = stability
  const windowTime = Number.isFinite(requiredS) && requiredS > 0 && Number.isFinite(elapsedS)
    ? `${Math.min(requiredS, Math.max(0, elapsedS)).toFixed(1)} / ${requiredS.toFixed(1)} 秒`
    : "—"
  const required = stability.holdRequiredS
  const holdElapsed = stability.holdElapsedS
  if (typeof required !== "number" || !Number.isFinite(required) || required < 0 || typeof holdElapsed !== "number" || !Number.isFinite(holdElapsed)) {
    return result(stability.powerStable ? "已稳定" : "判稳中", stability.powerStable ? "success" : "warning", waitingForPower ? windowTime : "—", "当前后端未提供稳定后的保持计时。")
  }
  const frozen = usable && state === "waiting_voltage" && stability.holdPaused
  const elapsed = usable && (stability.powerStable || frozen) ? Math.min(required, Math.max(0, holdElapsed)) : 0
  const holdTime = required === 0 ? "—" : `${elapsed.toFixed(1)} / ${required.toFixed(1)} 秒`
  const time = waitingForPower ? windowTime : holdTime
  const detail = stability.swingHold
    ? `累计稳定 ${required} 秒后读压。正常往返波动时保留进度，漂移、突跳、采样中断或光谱失稳时重新计时。`
    : required === 0
    ? "完成连续确认后直接读取最终电压，并复核功率。"
    : `判稳后连续保持 ${required} 秒才继续，采样或稳定中断后重新计时。`
  if (preparing) return result("等待判稳", "normal", time, detail)
  if (state === "paused") return result("已暂停", "warning", usable ? time : "—", detail)
  if (["completed", "ramping_down"].includes(state)) {
    return result(usable && stability.powerStable ? "末点已稳定" : "判稳已结束", usable && stability.powerStable ? "success" : "normal", usable ? time : "—", detail)
  }
  if (!usable) return result("等待采样", "warning", time, detail)
  if (frozen) return result("波动中，计时暂停", "warning", holdTime, detail)
  if (stability.powerStable) {
    if (["adjusting", "waiting_center"].includes(auto?.integration?.stage ?? "")) {
      return result("自动积分中", "warning", time, `${detail}正在调整积分时间，达标后固定采集光谱。`)
    }
    return stability.wavelengthRequired && !stability.wavelengthStable
      ? result("等待波长稳定", "warning", time, `${detail}功率已稳定，等待波长满足条件。`)
      : result(required === 0 ? "已稳定" : elapsed < required ? "保持中" : "保持完成", "success", time, detail)
  }
  return result("判稳中", "warning", time, detail)
}

export function formatTestDuration(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "—"
  const whole = Math.floor(seconds)
  const hours = Math.floor(whole / 3600)
  const minutes = Math.floor(whole % 3600 / 60)
  const remainder = whole % 60
  return `${hours ? `${hours}:` : ""}${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`
}

export function automaticStoragePresentation(auto: Automatic) {
  // A finished workflow and an Excel path alone do not prove journal persistence.
  const recorded = Math.max(0, auto.savedPointCount ?? 0)
  const journalSaved = auto.runContext?.selectedScriptId !== "timed-aging" && Boolean(auto.journalPath && recorded > 0)
  const exported = auto.exportStatus === "completed" && Boolean(auto.exportPath)
  const label = journalSaved ? "本地已保存" : exported ? "Excel 已保存" : "未保存测试点"
  const exportLabel = auto.exportStatus === "failed" ? "Excel 导出失败"
    : auto.exportStatus === "completed" && exported ? "Excel 已生成"
    : ["queued", "exporting", "pending"].includes(auto.exportStatus ?? "") ? "Excel 生成中"
    : ""
  return { label, exportLabel, saved: journalSaved || exported, exportFailed: auto.exportStatus === "failed" }
}
