import type { ReactNode } from "react"
import { CircleCheck, FolderOpen, Gauge, Play, Plug, Power, SlidersHorizontal, Square, Unplug, Zap } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import type { UpdateConfig } from "@/features/configuration/model"
import { formatNumber, StatusDot } from "@/features/shared/controls"
import type { AppConfiguration } from "@/lib/backend"
import type { RunCommand } from "@/lib/command-contract"
import { agingVoltage, type AgingSnapshot } from "@/lib/aging-lanes"
import { identityFor } from "@/lib/device-identity"
import { powerMeterProfileForResource, powerMeterResourceValue } from "@/lib/power-meter-resource"
import { AZ_MAX_CURRENT_A, AZ_MAX_VOLTAGE_V, COTEK_MAX_CURRENT_A, COTEK_MAX_VOLTAGE_V, serialPowerSupply } from "@/lib/power-supply"
import { InstrumentArt } from "@/features/devices/instrument-art"

type DeviceProps = {
  config: AppConfiguration
  snap: AgingSnapshot
  disabled: boolean
  unavailable: boolean
  needsStop: boolean
  update: UpdateConfig
  run: RunCommand
  configure?: () => void
}

type Voltage = NonNullable<ReturnType<typeof agingVoltage>>

export function VoltageInput({ voltage, update, disabled }: {
  voltage: Voltage; update: UpdateConfig; disabled: boolean
}) {
  return <Input type="number" aria-label="输出电压 (V)" inputMode="decimal" min={0} max={voltage.max}
    step={voltage.voltageKey === "azVoltageV" ? "0.001" : "0.1"} disabled={disabled || voltage.locked}
    aria-invalid={!!voltage.error} value={Number.isFinite(voltage.value) ? voltage.value : ""}
    onChange={e => update(voltage.voltageKey, e.currentTarget.valueAsNumber)} />
}

function DeviceSection({ device, label, status, online, alert, info, configure, powerSetup, actions, children }: {
  powerSetup?: boolean
  device: "supply" | "meter"; label: string; status: string; online: boolean; alert: boolean
  info: { model: string; identity: string; description: string; rating?: string }
  configure?: () => void; actions: ReactNode; children?: ReactNode
}) {
  const title = <div className="aging-device-title">
    {device === "meter" ? <Gauge /> : powerSetup ? <Zap /> : <Power />}<h3>{label}</h3>
    <span className="aging-device-status" data-alert={alert}>
      <StatusDot state={alert ? "error" : online ? "connected" : "idle"} />{status}
    </span>
    {configure && <Button className="instrument-settings" variant="ghost" onClick={configure}>
      <SlidersHorizontal />{label}设置
    </Button>}
  </div>
  if (powerSetup) {
    return <section className="station-power-control" aria-label={label}>
      {title}
      <div className="station-power-overview">
        <div className="station-power-model">
          <strong>{info.model}</strong>
          <p>{info.rating || info.identity}</p>
        </div>
        <InstrumentArt kind="supply" />
        {actions}
      </div>
      {children}
    </section>
  }
  if (configure) {
    return <section className="station-instrument" aria-label={label}>
      {title}
      <div className="instrument-identity">
        <div><strong>{info.model}</strong><p>{info.identity}</p></div>
        <InstrumentArt kind={device} />
      </div>
      {children}
      {actions}
    </section>
  }
  return <section className="aging-device-panel" aria-label={label}>
    <div className="aging-device-row">
      <div className="aging-device-info">{title}<p>{info.description}</p></div>
      <div className="aging-device-actions">{actions}</div>
    </div>
    {children}
  </section>
}

function portName(resource: string) {
  return resource.replace(/^ASRL(\d+)::INSTR$/i, "COM$1")
}

function supplyInfo(config: AppConfiguration, snap: AgingSnapshot) {
  const { powerSupply: psu } = snap.devices
  const kind = config.powerSupplyKind
  const supply = serialPowerSupply(kind)
  const resource = supply ? config[supply.resourceKey] : config.ch341SelectedLocationPath
  const row = identityFor(psu, resource, kind, config.azAddress)
  const address = kind === "az" ? config.azAddress.toString(16).toUpperCase()
    : kind === "cotek" ? config.cotekAddress : kind === "ru" ? config.ruAddress : null
  const port = supply ? portName(resource) : psu.ch341?.ports?.find(p => p.locationPath === resource)?.name || resource
  const model = [row?.name, supply?.model ?? "CH341 I²C"].filter(Boolean).join(" · ")
  const identity = [port || "未选择端口", address != null && port && "地址 " + address,
    row?.serial && "SN " + row.serial].filter(Boolean).join(" · ")
  const rating = kind === "az" ? "额定 " + AZ_MAX_VOLTAGE_V + " V / " + AZ_MAX_CURRENT_A + " A"
    : kind === "cotek" ? "额定 " + COTEK_MAX_VOLTAGE_V + " V / " + COTEK_MAX_CURRENT_A + " A" : undefined
  const description = [model, identity].join(" · ")
  return { supply, resource, row, model, identity, description, rating }
}

export function StationPower({ config, snap, disabled, unavailable, needsStop, update, run, configure, powerSetup = false, check = false }: DeviceProps & {
  powerSetup?: boolean; check?: boolean
}) {
  const { powerSupply: psu } = snap.devices
  const info = supplyInfo(config, snap)
  const { supply, resource, row } = info
  const voltage = agingVoltage(snap, config)
  const unconfirmed = snap.safety.shutdown.requested && !snap.safety.shutdown.confirmed
  const unknown = unavailable || unconfirmed || psu.state === "error" || Boolean(supply && psu.connected && psu.outputEnabled == null)
  const status = unavailable ? "状态未知" : unconfirmed ? "下电未确认" : psu.state === "error" ? "异常" : psu.detecting ? "识别中"
    : !psu.connected ? "未连接" : unknown ? "输出状态未知" : psu.outputEnabled ? "输出中" : "已连接"
  const hint = !voltage ? "" : unknown ? "请核查电源状态" : voltage.error
    || (!psu.connected ? "连接电源后可下发电压" : voltage.applied ? "已下发 " + voltage.sent + " V"
      : voltage.locked ? "请先关闭输出" : voltage.sent != null ? "上次下发 " + voltage.sent + " V，请重新设置" : "等待下发电压")
  const ConnectionIcon = psu.connected ? Unplug : Plug
  const showControls = powerSetup || !!configure
  return <DeviceSection device="supply" powerSetup={powerSetup} label={powerSetup ? "电源控制" : "电源"} status={status} info={info}
    online={!!psu.connected} alert={unknown} configure={configure} actions={(!check || !psu.connected) &&
      <Button variant="outline" disabled={disabled || (!psu.connected && (!resource || row?.conflict))}
        onClick={() => psu.connected ? void run("powerSupply.disconnect") : void run("powerSupply.connect", {}, true)}>
        {showControls && <ConnectionIcon />}{psu.connected ? "安全断开电源" : "连接电源"}
      </Button>}>
    {voltage ? <div className="aging-voltage-row">
      <label><span>输出电压{!showControls && " (V)"}</span>
        <VoltageInput voltage={voltage} update={update} disabled={disabled || needsStop} />
        {showControls && <span className="instrument-unit">V</span>}
      </label>
      <Button variant="outline" disabled={disabled || needsStop || !voltage.canSend}
        onClick={() => void run("powerSupply.setVoltage", { voltageV: voltage.value }, true)}>设置电压</Button>
      <span role="status" className="aging-voltage-hint" data-error={!!voltage.error}>
        {showControls && voltage.applied && !unknown && <CircleCheck />}{hint}
      </span>
    </div> : showControls && <div className="instrument-readout">
      <span>输出电压</span><span className="instrument-unavailable">CH341 不支持设置电压</span>
    </div>}
  </DeviceSection>
}

function meterInfo(config: AppConfiguration, snap: AgingSnapshot) {
  const meter = snap.devices.powerMeter
  const resource = powerMeterResourceValue(config.powerMeterResource)
  const row = identityFor(meter, resource)
  const saved = snap.configuration
  const sameMeter = resource && resource === powerMeterResourceValue(saved.powerMeterResource)
  const serial = row?.serial ?? powerMeterProfileForResource(meter.resourceProfiles, resource)?.serialNumber
    ?? (sameMeter ? saved.powerMeterSerialNumber : "")
  const head = resource.match(/^OPHIR::USB::(.+)$/i)?.[1]
  const detected = meter.resources?.find(item => powerMeterResourceValue(item) === resource)?.split("|")[0].trim()
  const type = head ? "Ophir USB" : detected && detected !== resource ? detected : ""
  const model = [row?.name, type].filter(Boolean).join(" · ") || (resource ? "光功率计" : "未选择功率计")
  const port = head ? "表头 SN " + head : portName(resource)
  const identity = [port, serial && "探头 SN " + serial].filter(Boolean).join(" · ") || "请选择设备"
  const description = [row?.name, head && "Ophir USB", resource ? identity : "未选择功率计"].filter(Boolean).join(" · ")
  return { resource, row, model, identity, description }
}

export function StationResources({ config, snap, powerStatus, meterStatus }: Pick<DeviceProps, "config" | "snap"> & {
  powerStatus: ReactNode; meterStatus: ReactNode
}) {
  const supply = supplyInfo(config, snap)
  const meter = meterInfo(config, snap)
  return <dl className="aging-resources">
    <div>
      <dt><Power />电源</dt>
      <dd className="aging-resource-status">{powerStatus}</dd>
      <dd title={supply.description}>
        <strong>{supply.model}</strong><span>{supply.identity}</span>
        <InstrumentArt kind="supply" />
      </dd>
    </div>
    <div>
      <dt><Gauge />功率计</dt>
      <dd className="aging-resource-status">{meterStatus}</dd>
      <dd title={meter.description}>
        <strong>{meter.model}</strong>{meter.resource && <span>{meter.identity}</span>}
        <InstrumentArt kind="meter" />
      </dd>
    </div>
    <div><dt><FolderOpen />记录目录</dt><dd title={config.outputDir}>{config.outputDir || "未选择目录"}</dd></div>
  </dl>
}

export function StationMeter({ config, snap, disabled, unavailable, needsStop, run, configure }: DeviceProps) {
  const meter = snap.devices.powerMeter
  const info = meterInfo(config, snap)
  const { resource, row } = info
  const alert = unavailable || meter.state === "error" || meter.quality === "saturated" || !!(meter.running && meter.quality === "invalid")
  const live = !alert && !meter.detecting && meter.running && meter.ready && meter.quality === "live" && Number.isFinite(meter.powerW)
  const status = unavailable ? "状态未知" : meter.detecting ? "识别中" : alert ? "读数异常" : live
    ? configure ? "采集中" : "采集中 · " + formatNumber(meter.powerW, " W", 3)
    : meter.running ? "等待读数" : "未采集"
  return <DeviceSection device="meter" label="功率计" status={status} info={info}
    online={!!live} alert={alert} configure={configure} actions={!meter.running
      ? <Button variant="outline" disabled={disabled || !resource || row?.conflict}
        onClick={() => void run("powerMeter.start", {}, true)}>{configure && <Play />}启动功率计</Button>
      : configure && <Button variant="outline" disabled={disabled || needsStop} onClick={() => void run("powerMeter.stop")}>
        <Square />停止功率采集
      </Button>}>
    {configure && <div className="instrument-readout">
      <span>实时功率</span>
      <div><strong>{live ? formatNumber(meter.powerW, "", 3) : "—"}</strong><span className="instrument-unit">W</span></div>
    </div>}
  </DeviceSection>
}
