/** Decorative silhouettes only. Device identity comes from the selected resource. */
export function InstrumentArt({ kind }: { kind: "supply" | "meter" | "spectrometer" }) {
  return <svg className="instrument-art" viewBox="0 0 156 112" aria-hidden="true" fill="var(--housing)"
    stroke="currentColor" strokeWidth="1.15" strokeLinecap="round" strokeLinejoin="round">
    {kind === "supply" ? <BenchSupply /> : kind === "meter" ? <SensorHead /> : <Spectrometer />}
  </svg>
}

function Spectrometer() {
  return <>
    <path d="M12 51 99 12q3-1 6 0l40 8q4 1 4 5v31q0 4-4 6L59 101z" fill="var(--shade)" />
    <path d="M12 51 99 12q3-1 6 0l40 8q4 1 4 5L60 65z" />
    <g fill="none">
      {Array.from({ length: 7 }, (_, i) => <path key={i}
        d="m20 52 84-38" transform={`translate(${i * 6} ${i * 1.25})`} />)}
      {Array.from({ length: 6 }, (_, i) => <path key={i}
        d="m63 68 83-38" transform={`translate(0 ${i * 5.25})`} />)}
    </g>
    <g transform="matrix(1 .21 0 1 10 50)">
      <rect width="51" height="41" rx="5" />
      <rect x="2" y="2" width="47" height="37" rx="4" fill="var(--shade)" />
      {[6, 45].map(x => <g key={x}><circle cx={x} cy="6" r="1.5" /><circle cx={x} cy="35" r="1.5" /></g>)}
      <ellipse cx="26" cy="20" rx="11" ry="12" />
      <path d="M30 28 18 36 8 21l13-8a8 9 0 0 1 9 15z" fill="var(--shade)" />
      <path d="M18 16a8 9 0 0 1 9 15m-12-13a8 9 0 0 1 9 15m-12-13a8 9 0 0 1 9 15" fill="none" />
      <ellipse cx="13" cy="28" rx="8" ry="9" />
      <ellipse cx="13" cy="28" rx="5" ry="6" fill="var(--aperture)" />
    </g>
  </>
}

function BenchSupply() {
  return <>
    <g fill="var(--shade)">
      <path d="M16 88v6q6 3 12 1v-6M80 92v7q6 3 12 1v-7M130 74v6q5 2 10-2v-7" />
      <path d="M99 37l47-21v56q0 3-3 4l-45 21z" />
    </g>
    <path d="M8 32l45-19q3-1 6-1l84 2q3 0 4 3l-47 21z" />
    <g transform="matrix(1 .055 0 1 6 32)">
      <rect width="96" height="60" rx="4" />
      <rect x="10" y="9" width="49" height="23" rx="2" fill="var(--shade)" />
      <path d="M12 30V11h45M1 55h94" strokeWidth=".7" fill="none" />
      <g fill="var(--shade)">
        <rect x="10" y="40" width="10" height="8" rx="2" />
        <circle cx="32" cy="44" r="3" /><circle cx="44" cy="44" r="3" /><circle cx="56" cy="44" r="3" />
        <circle cx="75" cy="43" r="8" />
      </g>
      <circle cx="73" cy="43" r="7" />
      <path d="M73 37v3M69 29h12M64 13h2M64 23h2" fill="none" />
      <circle cx="75" cy="13" r="4" /><circle cx="75" cy="23" r="4" />
      <path d="M73 13h4m-2-2v4M73 23h4" strokeWidth=".9" />
    </g>
    <g transform="matrix(1 -.46 0 1 108 42)" strokeWidth="1.6">
      {Array.from({ length: 10 }, (_, i) => <path key={i} transform={"translate(" + i * 3.7 + " 0)"}
        d="M0 0v7m0 4v7m0 4v7m0 4v6" />)}
    </g>
    <path d="M103 40l42-19m-42 72l42-20" strokeWidth=".65" />
  </>
}

function SensorHead() {
  return <>
    <path d="M59 95l28-6 22 6v5l-27 7-23-6z" fill="var(--shade)" />
    <path d="M59 95l28-6 22 6-27 7zM82 102v5" />
    <path d="M78 68v27q5 3 11 0V68z" />
    <path d="M86 79v16" strokeWidth=".7" />
    <circle cx="83" cy="74" r="10" fill="var(--shade)" />
    <circle cx="81" cy="74" r="9" /><circle cx="81" cy="74" r="3.4" />
    <g transform="translate(59 46) rotate(-15)">
      <path d="M0-32h48a21 32 0 0 1 0 64H0z" fill="var(--shade)" />
      <ellipse cx="48" rx="21" ry="32" />
      {Array.from({ length: 19 }, (_, i) => {
        const a = (i - 9) * Math.PI / 18
        const x = 21 * Math.cos(a), y = 32 * Math.sin(a)
        return <path key={i} transform={"translate(" + x + " " + y + ")"}
          d="M0 0h47l3 1.5H0z" strokeWidth=".85" />
      })}
      <path d="M0-33h6a22 33 0 0 1 0 66H0z" fill="var(--shade)" />
      <ellipse rx="22" ry="33" />
      <ellipse rx="11" ry="16" fill="var(--aperture)" />
      <path d="M5 14a11 16 0 0 1 0-28" fill="none" strokeWidth=".75" />
      {[-12, 12].map(x => <g key={x} fill="var(--shade)">
        <ellipse cx={x} cy="-18" rx="1.3" ry="1.9" /><ellipse cx={x} cy="18" rx="1.3" ry="1.9" />
      </g>)}
    </g>
  </>
}
