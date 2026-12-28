import type { DataDetail } from "./data-browser.ts"

// Bound retained numeric payload separately from the active plot and UI state.
// A full record can answer a single-current lookup, never the reverse.
export class SpectrumCache {
  private entries = new Map<string, { detail: DataDetail; bytes: number }>()
  private used = 0
  private budget: number

  constructor(budget = 64 * 1024 * 1024) {
    this.budget = budget
  }

  clear() {
    this.entries.clear()
    this.used = 0
  }

  get(key: string) {
    const hit = this.entries.get(key)
    if (!hit) return
    this.entries.delete(key)
    this.entries.set(key, hit)
    return hit.detail
  }

  set(key: string, detail: DataDetail) {
    const bytes = (detail.spectra ?? []).reduce(
      (sum, row) => sum + 8 * (row.wavelengthNm.length + row.intensity.length), 0,
    )
    this.remove(key)
    if (bytes > this.budget) return
    this.entries.set(key, { detail, bytes })
    this.used += bytes
    while (this.used > this.budget || this.entries.size > 10) {
      this.remove(this.entries.keys().next().value!)
    }
  }

  private remove(key: string) {
    this.used -= this.entries.get(key)?.bytes ?? 0
    this.entries.delete(key)
  }
}
