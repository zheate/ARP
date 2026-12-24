import { agingMetrics, agingVoltage, type AgingLane } from "./aging-lanes.ts"

const storageKey = "power-test.aging.visible-stations.v1"

export function readAgingSelection(): number[] {
  try {
    const value: unknown = JSON.parse(window.localStorage.getItem(storageKey) ?? "[]")
    if (Array.isArray(value) && value.every(n => Number.isSafeInteger(n) && n > 0)) return value
  } catch {
    // A missing or unreadable preference must never hide a station.
  }
  return []
}

export function saveAgingSelection(numbers: number[]) {
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(numbers))
  } catch {
    // The current window can still use the selection.
  }
}

function stationState({ snapshot: snap, fault, pending }: AgingLane) {
  if (fault) return { text: "异常", tone: "bad", locked: true }
  if (!snap) return { text: "初始化中", tone: "idle", locked: pending }

  const { automaticTest: auto, devices: { powerSupply, powerMeter }, safety: { shutdown } } = snap
  if (snap.recovery?.locked) return { text: "输出未知", tone: "bad", locked: true }
  if (snap.communicationFault) return { text: "通信异常", tone: "bad", locked: true }
  if (auto.state === "idle" && snap.recovery?.records.length) return { text: "待恢复", tone: "warning", locked: true }
  const metrics = agingMetrics(snap)
  const deviceError = powerSupply.state === "error" || powerMeter.state === "error"
    || powerMeter.quality === "saturated" || (powerMeter.running && powerMeter.quality === "invalid")
  if (metrics.fault || auto.exportError || deviceError) return { text: "异常", tone: "bad", locked: true }
  if (auto.state === "ramping_down") return { text: "下电中", tone: "live", locked: true }
  if (auto.state === "paused") return { text: "已暂停", tone: "warning", locked: true }
  if (snap.settling) return { text: "首点稳定中", tone: "live", locked: true }
  if (auto.state === "setting_current" || (auto.state === "waiting_voltage" && auto.currentDwellElapsedS == null)) {
    return { text: "升流中", tone: "live", locked: true }
  }
  if (!metrics.completed && auto.state !== "idle") return { text: "老化中", tone: "live", locked: true }
  if (powerSupply.outputEnabled || agingVoltage(snap, snap.configuration)?.locked || (metrics.completed && !shutdown.confirmed)) {
    return { text: "待下电", tone: "warning", locked: true }
  }
  if (metrics.completed) {
    const succeeded = auto.terminalOutcome === "succeeded"
    return { text: succeeded ? "已完成" : "已停止", tone: succeeded ? "good" : "idle", locked: pending || auto.exportStatus === "exporting" }
  }
  return { text: "空闲", tone: "idle", locked: pending }
}

// Re-evaluate live overrides on every overview, without changing the saved selection.
export function agingLayout(lanes: AgingLane[], selected: number[]) {
  const showAll = !lanes.some(lane => selected.includes(lane.number))
  return lanes.map(lane => {
    const state = stationState(lane)
    return { lane, state, shown: showAll || state.locked || selected.includes(lane.number) }
  })
}

export type StationState = ReturnType<typeof stationState>

// Include hidden stations. An idle test can still have live instrument feedback.
export function agingPollDelay(lanes: AgingLane[]) {
  const allIdle = lanes.length === 4 && lanes.every(lane => {
    const snap = lane.snapshot
    if (!snap || snap.automaticTest.state !== "idle" || stationState(lane).locked) return false
    const { powerSupply, powerMeter } = snap.devices
    return !powerSupply.detecting && !powerMeter.detecting && !powerMeter.running
  })
  return allIdle ? 2000 : 400
}
