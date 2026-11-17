// Isolated product-chart regression fixture. No bridge or device access.
import { createRoot } from 'react-dom/client'
import { flushSync } from 'react-dom'
import { PowerRealtimeChart } from '../../src/features/charts/realtime'
import { DEMO_SNAPSHOT } from '../../src/lib/demo-snapshot'
import '../../src/index.css'
import '../../src/workbench-appearance.css'

const root = createRoot(document.getElementById('root')!)
let power = Array.from({ length: 2801 }, (_, i) => ({ elapsedS: i / 20, powerW: i % 17 === 0 ? 0 : -0.1 * (1 + Math.floor(i / 3) % 4) }))
function render() {
  flushSync(() => root.render(<div style={{ width: '100%', height: 340 }}>
    <PowerRealtimeChart snapshot={{ ...DEMO_SNAPSHOT, measurements: { ...DEMO_SNAPSHOT.measurements!, power } }} stretch latestPointMarkerStyle="point" />
  </div>))
}
Object.assign(window, { powerScrollRegression: { advance() {
  const i = power.length
  power = [...power, { elapsedS: i / 20, powerW: i % 17 === 0 ? 0 : -0.1 * (1 + Math.floor(i / 3) % 4) }]
  // The product snapshots use immutable array identities.
  render()
}, render, get visibleTimes() { return power.filter(p => p.elapsedS >= power.at(-1)!.elapsedS - 60).map(p => p.elapsedS) } } })
render()
