import { useState } from "react"
import { NativeSelect } from "@/components/native-select"
import type { BackendSnapshot } from "@/lib/backend"
import "./thermal-analysis.css"
import { estimateThermal, thermalReference, type DataDetail } from "@/lib/data-browser"

const storageKey = "power-test.thermal.coefficient"
const presets = ["0.06", "0.33"]

function savedCoefficient() {
  try {
    const raw = localStorage.getItem(storageKey)
    if (raw && Number.isFinite(Number(raw)) && Number(raw) > 0) return raw
  } catch { /* Storage can be disabled in the WebView. */ }
  return presets[0]
}

function useThermalSettings(temperature: string) {
  const [coefficient, setCoefficient] = useState(savedCoefficient)
  const [custom, setCustom] = useState(!presets.includes(coefficient))
  const [override, setBase] = useState<string>()
  const base = override ?? thermalReference(temperature)
  const edited = override !== undefined
  const [saveError, setSaveError] = useState(false)
  function changeCoefficient(value: string) {
    setCoefficient(value)
    if (!Number.isFinite(Number(value)) || Number(value) <= 0) return
    try {
      localStorage.setItem(storageKey, value)
      setSaveError(false)
    } catch { setSaveError(true) }
  }
  return { coefficient, custom, setCustom, changeCoefficient, base, setBase, edited, saveError }
}

function ThermalFields({ settings, live = false }: { settings: ReturnType<typeof useThermalSettings>; live?: boolean }) {
  const { coefficient, custom, setCustom, changeCoefficient, base, setBase, edited } = settings
  return (
      <div className={live ? "thermal-live-fields" : "db-chart-toolbar"}>
        <div className="flex flex-wrap items-center gap-2 text-[13px]">{live ? "温漂系数" : "波长温漂系数"}
          <NativeSelect aria-label="波长温漂系数" value={custom ? "custom" : coefficient}
            onChange={value => {
              setCustom(value === "custom")
              if (value !== "custom") changeCoefficient(value)
            }}>
            {presets.map(value => <option key={value} value={value}>{value}</option>)}
            <option value="custom">自定义</option>
          </NativeSelect>
          {custom && <input type="number" step="any" aria-label="自定义波长温漂系数"
            value={coefficient} onChange={event => changeCoefficient(event.target.value)} />}
          nm/℃
        </div>
        <label>{live && !edited && base ? "底板（预填）" : "底板温度"}
          <input type="number" step="any" aria-label="底板温度" value={base} placeholder="请输入"
            onChange={event => setBase(event.target.value)} /> ℃
        </label>
      </div>
  )
}

type LiveData = NonNullable<BackendSnapshot["measurements"]>["thermal"]

function ThermalReading({ data, settings }: { data: LiveData; settings: ReturnType<typeof useThermalSettings> }) {
  const { coefficient, base } = settings
  const points = data?.points ?? []
  const result = estimateThermal(points, Number(coefficient), base === "" ? null : Number(base))
  if ("reason" in result) {
    return <span role="status">{points.length < 2 && Number(coefficient) > 0
      ? "等待 2 个有效电流点（含电压、功率和质心波长）" : result.reason}</span>
  }
  const latest = result.rows[result.rows.length - 1]
  const complete = latest.rowId === points[points.length - 1].rowId
  return <>
    <span title="按已记录的有效点拟合质心波长与发热功率">估算热阻 <strong>{result.resistance.toFixed(3)} ℃/W</strong></span>
    {complete ? <span>{latest.currentA} A 估算结温 <strong>{latest.junctionC === null ? "请填底板温度" : latest.junctionC.toFixed(2) + " ℃"}</strong></span>
      : <span>最新点数据不全，结温不可用</span>}
    <span className="text-muted-foreground">{result.rows.length}/{points.length} 点</span>
  </>
}

export function LiveThermal({ data, temperature }: { data: LiveData; temperature: string }) {
  const [enabled, setEnabled] = useState(false)
  const settings = useThermalSettings(data?.temperature ?? temperature)
  const [session, setSession] = useState(data?.sessionId)
  // Keep an operator's pre-run entry for the first point, never for the next sample.
  if (session !== data?.sessionId) {
    setSession(data?.sessionId)
    if (session) settings.setBase(undefined)
  }
  return (
    <section className="thermal-live" aria-label="实时热阻与结温">
      <div className="thermal-live-line">
        <label><input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} />热阻与结温</label>
        {enabled && <ThermalReading data={data} settings={settings} />}
      </div>
      {enabled && <ThermalFields settings={settings} live />}
      {enabled && settings.saveError && <span role="alert">无法保存系数，当前计算仍有效</span>}
    </section>
  )
}

export function ThermalAnalysis({ detail, enabled }: { detail: DataDetail; enabled: boolean }) {
  const settings = useThermalSettings(detail.record.temperature)
  const { coefficient, base, edited, saveError } = settings
  if (!enabled) return null
  const result = estimateThermal(detail.points, Number(coefficient), base === "" ? null : Number(base))
  return (
    <section className="db-thermal" aria-label="热阻与结温估算">
      <ThermalFields settings={settings} />
      {!edited && base && <p className="db-help">暂用记录温度「{detail.record.temperature}」作为底板温度，请按实测值修正</p>}
      {saveError && <p role="alert">无法保存系数，当前计算仍有效</p>}
      {"reason" in result ? <p role="status">{result.reason}</p> : (
        <>
          <div className="db-chart-toolbar" aria-live="polite">
            <span>估算热阻 <strong>{result.resistance.toFixed(3)} ℃/W</strong></span>
            <span>{result.highest.currentA} A 估算结温 <strong>{result.highest.junctionC?.toFixed(2) ?? "—"} ℃</strong></span>
            <span className="db-help">全记录拟合 {result.rows.length}/{detail.points.length} 点 · R² {result.fit.rSquared?.toFixed(5) ?? "—"}</span>
          </div>
          {result.highest.junctionC === null && <p role="status">请输入有效底板温度以估算结温</p>}
          <details>
            <summary>逐点温升与结温（估算）</summary>
            <p className="db-help">热阻 = 质心波长对发热功率（电流 × 电压 − 光功率）的拟合斜率 ÷ 波长温漂系数</p>
            <p className="db-help">结温 = 底板温度 + 热阻 × 发热功率。假设底板温度恒定，各点达到热稳态，波长变化均来自温升。</p>
            <div className="db-table-scroll">
              <table className="db-data-table">
                <thead><tr><th>电流 (A)</th><th>发热功率 (W)</th><th>温升 (℃)</th><th>结温 (℃)</th></tr></thead>
                <tbody>{result.rows.map(row => (
                  <tr key={row.rowId}><td>{row.currentA}</td><td>{row.heatW.toFixed(3)}</td>
                    <td>{row.riseC.toFixed(2)}</td><td>{row.junctionC?.toFixed(2) ?? "—"}</td></tr>
                ))}</tbody>
              </table>
            </div>
          </details>
        </>
      )}
    </section>
  )
}
