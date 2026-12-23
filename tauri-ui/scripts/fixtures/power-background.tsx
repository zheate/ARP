// Production dialogs with isolated example state. No bridge/device access.
import { useState } from "react"
import { createRoot } from "react-dom/client"
import { DeviceSettingsDialog, type DeviceSettingsKind } from "../../src/features/devices/settings"
import { ManualPage } from "../../src/features/manual/page"
import { emptyConfig } from "../../src/features/configuration/model"
import { DEMO_SNAPSHOT } from "../../src/lib/demo-snapshot"
import type { AppConfiguration, BackendSnapshot } from "../../src/lib/backend"
import type { RunCommand } from "../../src/lib/command-contract"
import "../../src/index.css"
import "../../src/workbench-appearance.css"

const learned = new URLSearchParams(window.location.search).has("learned")
const supplyPreview = new URLSearchParams(window.location.search)
const laserpoint = supplyPreview.has("laserpoint")
const initialConfig: AppConfiguration = {
  ...emptyConfig, ...DEMO_SNAPSHOT.configuration!, setCurrentA: 0,
  powerSupplyKind: (supplyPreview.get("supply") as AppConfiguration["powerSupplyKind"]) || DEMO_SNAPSHOT.configuration!.powerSupplyKind,
  ...(laserpoint ? { powerMeterDriverKind: "laserpoint" } : {}),
}
const previewMeter = structuredClone(DEMO_SNAPSHOT.devices.powerMeter)
if (laserpoint) {
  previewMeter.resources = previewMeter.resources?.map(label => label.replace("Caihuang CHLP-P", "LaserPoint"))
  if (previewMeter.coefficientLibrary) previewMeter.coefficientLibrary.driverKind = "laserpoint"
  for (const profile of previewMeter.resourceProfiles ?? []) {
    if (profile.resource !== initialConfig.powerMeterResource) continue
    profile.driverKind = "laserpoint"
    if (profile.coefficientLibrary) profile.coefficientLibrary.driverKind = "laserpoint"
  }
}

function Fixture() {
  const [kind, setKind] = useState<DeviceSettingsKind | null>(null)
  const [config, setConfig] = useState<AppConfiguration>(initialConfig)
  const [snapshot, setSnapshot] = useState<BackendSnapshot>({ ...DEMO_SNAPSHOT,
    safety: { ...DEMO_SNAPSHOT.safety, manualControlsAllowed: true },
    configuration: initialConfig,
    devices: { ...DEMO_SNAPSHOT.devices,
      powerSupply: { ...DEMO_SNAPSHOT.devices.powerSupply, connected: supplyPreview.has("connected"), outputEnabled: supplyPreview.has("output") },
      powerMeter: { ...previewMeter, running: false, powerBackground: {
        mode: "shadow", algorithm: "background-dual-window-v1", state: learned ? "SN DEMO-PROBE：已记住反复跳动量" : "尚未学习跳动量", job: null,
        parametersConfirmed: learned, responseParametersConfirmed: learned,
        model: learned ? { model_id: "example-background", quantization_w: 0.001, quantization_source: "observed-grid-v1",
          center_w: 0.0005, noise_sigma_w: 0.0005, shift_guard_w: 0.001, slope_guard_w_s: 0.00005, created_at: "2026-10-23" } : null,
        decision: { stable: false, reason: "参数待确认（仅诊断）",
          metrics: null, tolerance_w: null, noise_limit_w: null, guarded_shift_w: null, guarded_drift_w: null },
      } },
      spectrometer: { ...DEMO_SNAPSHOT.devices.spectrometer, running: false },
    }, automaticTest: { ...DEMO_SNAPSHOT.automaticTest, state: "idle" },
  })
  const run: RunCommand = async (method, params) => {
    if (method === "powerMeter.setRelativeZero") {
      const enabled = Boolean((params as { enabled: boolean }).enabled)
      setSnapshot(s => ({ ...s, devices: { ...s.devices, powerMeter: { ...s.devices.powerMeter,
        relativeZero: { mode: "software", enabled, offsetW: enabled ? 0.25 : 0, serialNumber: config.powerMeterSerialNumber, wavelengthNm: config.powerMeterWavelengthNm },
      } } }))
    } else if (method === "powerSupply.connect" || method === "powerSupply.disconnect") {
      setSnapshot(s => ({ ...s, devices: { ...s.devices, powerSupply: { ...s.devices.powerSupply,
        connected: method === "powerSupply.connect", outputEnabled: false,
      } } }))
    } else if (method === "powerSupply.setOutput") {
      setSnapshot(s => ({ ...s, devices: { ...s.devices, powerSupply: { ...s.devices.powerSupply,
        outputEnabled: Boolean((params as { enabled: boolean }).enabled),
      } } }))
    } else if (method === "device.refresh") {
      const device = (params as { device: keyof BackendSnapshot["devices"] }).device
      setSnapshot(s => ({ ...s, devices: { ...s.devices, [device]: { ...s.devices[device], detecting: true } } }))
      await new Promise(resolve => setTimeout(resolve, 600))
      setSnapshot(s => ({ ...s, devices: { ...s.devices, [device]: { ...s.devices[device], detecting: false } } }))
    } else if (method === "spectrometer.start" || method === "spectrometer.stop") {
      setSnapshot(s => ({ ...s, devices: { ...s.devices, spectrometer: {
        ...s.devices.spectrometer, running: method === "spectrometer.start",
      } } }))
    } else if (method === "powerMeter.start" || method === "powerMeter.stop") {
      setSnapshot(s => ({ ...s, devices: { ...s.devices, powerMeter: { ...s.devices.powerMeter, running: method === "powerMeter.start",
        powerBackground: { ...s.devices.powerMeter.powerBackground!, detectedSettings: {
          fullScaleW: method === "powerMeter.start" ? 3000 : null,
          filter: "unavailable", softwareGain: config.softwareGain, intervalMs: config.powerMeterIntervalMs,
        } },
      } } }))
    } else if (method.startsWith("powerMeter.background.")) {
      setSnapshot(s => ({ ...s, devices: { ...s.devices, powerMeter: { ...s.devices.powerMeter,
        powerBackground: { ...s.devices.powerMeter.powerBackground!,
          state: method.endsWith("cancel") ? "学习已取消" : "学习跳动量 0.0 / 20 秒",
          job: method.endsWith("cancel") ? null : "learn" },
      } } }))
    }
  }
  if (supplyPreview.has("manual")) return <main style={{ padding: 20 }}>
    <ManualPage snapshot={snapshot} config={config} update={(key, value) => setConfig(c => ({ ...c, [key]: value }))} active pending={false} run={run} />
  </main>
  return <main style={{ padding: 24, minHeight: "110vh" }}>
    <p>本地界面验证：示例状态，无真实设备命令。</p>
    <div style={{ display: "flex", gap: 16 }} data-testid="cards">
      {(["powerSupply", "powerMeter", "spectrometer"] as const).map((device, index) => <button style={{ width: 200, height: 100, border: "1px solid #ccc" }} key={device} onClick={() => setKind(device)}>{["电源设置", "功率计设置", "光谱仪设置"][index]}</button>)}
    </div>
    {kind && <DeviceSettingsDialog kind={kind} open onClose={() => setKind(null)} onSave={async patch => {
      const saved = { ...config, ...patch }
      setConfig(saved)
      setSnapshot(s => ({ ...s, configuration: saved, devices: { ...s.devices, powerMeter: { ...s.devices.powerMeter,
        powerBackground: { ...s.devices.powerMeter.powerBackground!, responseParametersConfirmed: true },
      } } }))
    }} snapshot={snapshot} config={config}
      update={(key, value) => setConfig(c => ({ ...c, [key]: value }))} active pending={false} run={run} />}
  </main>
}
createRoot(document.getElementById("root")!).render(<Fixture />)
