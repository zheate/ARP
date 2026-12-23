import { useId, useLayoutEffect, useRef } from "react"
import type { DeviceIdentity } from "@/lib/backend"

/** Keep the selected unit visible when discovery restores a saved address. */
export function AzAddressList({ devices, selected, disabled, onSelect }: {
  devices: DeviceIdentity[]
  selected: number
  disabled: boolean
  onSelect: (address: number) => void
}) {
  const name = useId()
  const list = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const root = list.current
    const row = root?.querySelector<HTMLElement>("[data-selected=true]")
    if (!root || !row) return
    const offset = row.offsetTop - root.scrollTop
    if (offset < 0) root.scrollTop = row.offsetTop
    else if (offset + row.offsetHeight > root.clientHeight) {
      root.scrollTop = row.offsetTop + row.offsetHeight - root.clientHeight
    }
  }, [selected, devices.length])

  return <div ref={list} className="az-address-list" role="radiogroup" aria-label="电源地址">
    {devices.map(row => {
      const address = row.address
      if (address == null) return null
      return <label key={address} data-selected={selected === address} data-conflict={row.conflict}>
        <input type="radio" name={name} value={address} checked={selected === address}
          disabled={disabled || row.conflict} onChange={() => onSelect(address)} />
        <span>地址 {address.toString(16).toUpperCase()}</span>
        <span className="az-address-name" title={row.name}>{row.conflict ? "身份重复" : row.name}</span>
        <span className="az-address-serial">SN {row.serial}</span>
      </label>
    })}
  </div>
}
