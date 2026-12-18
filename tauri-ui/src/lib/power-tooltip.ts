const decimals = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2, maximumFractionDigits: 2, useGrouping: false,
})

export function formatPowerTooltip(value: number) {
  return decimals.format(Math.abs(value) < 0.005 ? 0 : value)
}

export function powerChange(power: number, reference: number | null | undefined) {
  if (reference == null || !Number.isFinite(reference) || reference <= 0) return null
  const percent = ((power - reference) / reference) * 100
  if (!Number.isFinite(percent)) return null

  // Allow for floating-point cancellation at exactly ±3%, before display rounding.
  const exceedsLimit = Math.abs(percent) > 3 + 100 * Number.EPSILON
  const text = formatPowerTooltip(percent)
  if (text === "0.00") return { text, color: "inherit" }
  return {
    text: percent > 0 ? `+${text}` : text,
    color: exceedsLimit ? "var(--app-danger)" : percent > 0 ? "var(--app-success)" : "var(--app-warning)",
  }
}
