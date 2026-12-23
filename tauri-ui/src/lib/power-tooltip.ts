const decimals = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2, maximumFractionDigits: 2, useGrouping: false,
})

export function formatPowerTooltip(value: number) {
  return decimals.format(Math.abs(value) < 0.005 ? 0 : value)
}

export function powerChangePercent(power: number, reference: number | null | undefined) {
  if (reference == null || !Number.isFinite(reference) || reference <= 0) return null
  const percent = ((power - reference) / reference) * 100
  return Number.isFinite(percent) ? percent : null
}

export function formatPowerChange(percent: number) {
  const text = formatPowerTooltip(percent)
  return percent > 0 && text !== "0.00" ? `+${text}` : text
}

export function powerChange(power: number, reference: number | null | undefined) {
  const percent = powerChangePercent(power, reference)
  if (percent == null) return null

  // Allow for floating-point cancellation at exactly ±3%, before display rounding.
  const exceedsLimit = Math.abs(percent) > 3 + 100 * Number.EPSILON
  const text = formatPowerChange(percent)
  if (text === "0.00") return { text, color: "inherit" }
  return {
    text,
    color: exceedsLimit ? "var(--app-danger)" : percent > 0 ? "var(--app-success)" : "var(--app-warning)",
  }
}
