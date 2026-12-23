import { useId } from "react"
import { Activity, AudioWaveform, FlaskConical, Layers, Play, SlidersHorizontal, Square } from "lucide-react"
import { Switch } from "radix-ui"
import { DeviceDetectButton } from "@/components/device-detect-button"
import { Field } from "@/components/field"
import { NativeSelect } from "@/components/native-select"
import { Button } from "@/components/ui/button"
import { SpectrumRealtimeChart } from "@/features/charts/realtime"
import type { UpdateConfig } from "@/features/configuration/model"
import { formatFixedNumber, formatMeasurementAge, NumberInput, StatusDot } from "@/features/shared/controls"
import type { AppConfiguration, BackendSnapshot } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"
import { pibMeasurement } from "@/lib/measurement-verdict"
import { formatSpectrumNumber } from "@/lib/spectrum-annotations"
import { InstrumentArt } from "./instrument-art"

const acquisition = [
  ["integrationTimeUs", "积分时间", "μs", "1"],
  ["spectrometerIntervalMs", "刷新间隔", "ms", "1"],
  ["spectrumAverageFrames", "平均帧数", "帧", "1"],
] as const

const specifications = [
  ["centerWavelengthSpecNm", "中心波长规格", "nm", "0.1"],
  ["centerWavelengthToleranceNm", "允许偏差", "nm", "0.1"],
  ["fwhmMaximumNm", "FWHM 上限", "nm", "0.01"],
  ["pibCenterWavelengthNm", "PIB 中心波长", "nm", "0.1"],
  ["pibHalfRangeNm", "PIB 半带宽", "nm", "0.1"],
  ["pibMinimumPercent", "PIB 下限", "%", "0.1"],
] as const

export function spectrumSettingsError(config: AppConfiguration) {
  for (const [key, label] of acquisition) {
    if (!Number.isInteger(config[key]) || config[key] <= 0) return `${label}必须是正整数`
  }
  if (config.spectrumAverageFrames > 20) return "平均帧数不能超过 20"
  for (const [key, label] of specifications) {
    const value = config[key]
    if (!Number.isFinite(value)) return `${label}必须是有效数值`
    if (key === "pibMinimumPercent") {
      if (value < 0 || value > 100) return "PIB 下限必须在 0% 到 100% 之间"
    } else if (key === "centerWavelengthToleranceNm") {
      if (value < 0) return "允许偏差不能小于 0"
    } else if (value <= 0) return `${label}必须大于 0`
  }
  if (config.pibHalfRangeNm >= config.pibCenterWavelengthNm) return "PIB 半带宽必须小于 PIB 中心波长"
  return ""
}

function SpectrumMonitor({ snapshot, config }: { snapshot: BackendSnapshot | null; config: AppConfiguration }) {
  const device = snapshot?.devices.spectrometer
  const selected = config.spectrometerResource === snapshot?.configuration?.spectrometerResource
  const running = selected && device?.running
  const saturated = running && (device.saturated || device.quality === "saturated")
  const stale = running && device.quality === "stale"
  const fault = selected && device?.state === "error"
  const live = running && device.ready !== false && !fault && !saturated && device.quality === "live" ? device : null
  const status = fault ? "采集异常" : saturated ? "已饱和" : stale ? "数据过期" : live ? "采集中" : running ? "等待读数" : "未采集"
  const { percent, invalid } = pibMeasurement(live?.pib ?? live?.pibPercent, live?.quality, config.pibMinimumPercent)
  const center = config.pibCenterWavelengthNm
  const halfWidth = config.pibHalfRangeNm
  const showCurve = (live || saturated) && !fault && !stale && snapshot?.measurements?.spectrum.wavelengthNm.length
  const empty = fault ? device?.detail || "光谱采集异常" : stale ? `最后光谱 · ${formatMeasurementAge(device?.ageMs)}`
    : saturated ? "光谱已饱和，指标无效" : running ? "等待光谱数据" : "暂无光谱"
  return <>
    <div className="meter-monitor__header">
      <strong><Activity aria-hidden="true" />实时光谱</strong>
      <span role="status"><StatusDot state={fault || saturated ? "error" : live ? "running" : stale ? "connecting" : "idle"} />{status}</span>
      <InstrumentArt kind="spectrometer" />
    </div>
    <div className="spectrum-settings__plot">
      {showCurve ? <>
        <SpectrumRealtimeChart snapshot={snapshot} smoothing={config.spectrumSmoothing ?? true}
          previewBand={[center - halfWidth, center + halfWidth]} />
        <span className="spectrum-settings__axis-unit">nm</span>
      </> : <p>{empty}</p>}
    </div>
    <dl className="spectrum-settings__metrics" aria-label="光谱读数">
      <div><dt>中心波长</dt><dd>{formatFixedNumber(live?.peakWavelengthNm, 3).replace(/(\.\d\d)0$/, "$1")} <small>nm</small></dd></div>
      <div><dt>FWHM</dt><dd>{formatFixedNumber(live?.fwhmNm, 3)} <small>nm</small></dd></div>
      <div><dt>PIB</dt><dd>{invalid ? "无效" : <>{formatSpectrumNumber(percent, 2)} <small>%</small></>}</dd></div>
    </dl>
  </>
}

export function SpectrometerSettingsForm({ snapshot, config, update, active, run }: {
  snapshot: BackendSnapshot | null; config: AppConfiguration; update: UpdateConfig; active: boolean; run: RunCommand
}) {
  const device = snapshot?.devices.spectrometer
  const resources = device?.resources ?? []
  const resource = resources.includes(config.spectrometerResource) ? config.spectrometerResource : ""
  const locked = !active || device?.detecting || device?.running
  const autoId = useId()
  const smoothingId = useId()
  const field = ([key, label, unit, step]: typeof acquisition[number] | typeof specifications[number]) => {
    const bandLocked = device?.running && (key === "pibHalfRangeNm" || key === "pibCenterWavelengthNm")
    const tolerance = key === "centerWavelengthToleranceNm"
    const frames = key === "spectrumAverageFrames"
    return <Field key={key} label={label} className="min-w-0">
      <div className="spectrum-settings__input" title={bandLocked ? "停止光谱采集后可修改 PIB 波段" : undefined}>
        {tolerance && <span aria-hidden="true">±</span>}
        <NumberInput aria-label={`${label} (${tolerance ? "± " : ""}${unit})`} value={config[key]}
          min={frames ? 1 : 0} max={frames ? 20 : key === "pibMinimumPercent" ? 100 : undefined}
          trailingUnit={unit} step={step} disabled={!active || bandLocked}
          onChange={value => update(key, frames ? Math.min(20, Math.max(1, Math.round(value))) : value)} />
      </div>
    </Field>
  }
  return <div className="meter-settings spectrum-settings">
    <div className="meter-settings__left">
      <Field label={<><Layers aria-hidden="true" />设备</>} className="meter-settings__device">
        <div className="device-resource-actions">
          <DeviceDetectButton detecting={device?.detecting} disabled={locked} onClick={() => run("device.refresh", { device: "spectrometer" }, true)} />
        </div>
        <NativeSelect disabled={locked} value={resource} onChange={value => update("spectrometerResource", value)}>
          <option value="">请选择光谱仪</option>
          {resources.map(item => <option key={item} value={item} title={item}>{item.replace(/\s*\|\s*/g, " · ").replace("设备 ID", "ID")}</option>)}
        </NativeSelect>
      </Field>
      <section aria-label="采集参数">
        <div className="spectrum-settings__heading">
          <h3 className="meter-setting-label"><SlidersHorizontal aria-hidden="true" />采集参数</h3>
          <label htmlFor={autoId}>自动积分</label>
          <Switch.Root id={autoId} className="theme-switch" disabled={!active} checked={config.autoIntegration} onCheckedChange={value => update("autoIntegration", value)}>
            <Switch.Thumb className="theme-switch__thumb" />
          </Switch.Root>
        </div>
        <div className="spectrum-settings__fields">{acquisition.map(field)}</div>
      </section>
      <section aria-label="测试规格">
        <h3 className="meter-setting-label"><FlaskConical aria-hidden="true" />测试规格</h3>
        <div className="spectrum-settings__fields">{specifications.map(field)}</div>
      </section>
      <div className="meter-settings__smoothing">
        <label className="meter-setting-label" htmlFor={smoothingId}><AudioWaveform aria-hidden="true" />光谱曲线平滑</label>
        <span>仅影响显示</span>
        <Switch.Root id={smoothingId} className="theme-switch" disabled={!active}
          checked={config.spectrumSmoothing ?? true} onCheckedChange={value => update("spectrumSmoothing", value)}>
          <Switch.Thumb className="theme-switch__thumb" />
        </Switch.Root>
      </div>
    </div>
    <aside className="meter-monitor" aria-label="光谱监测">
      <SpectrumMonitor config={config} snapshot={snapshot} />
      <div className="meter-monitor__commands">
        <Button className="meter-settings__acquire" aria-disabled={device?.detecting || undefined}
          disabled={!active || (!device?.running && !resource)}
          onClick={() => void (device?.running ? run("spectrometer.stop") : run("spectrometer.start", {}, true))}
          variant={device?.running ? "destructive" : "outline"}>
          {device?.running ? <><Square fill="currentColor" />停止采集</> : <><Play />开始采集</>}
        </Button>
      </div>
    </aside>
  </div>
}
