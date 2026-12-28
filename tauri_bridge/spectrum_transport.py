"""Negotiated live snapshots: one JSON line, then intensity and optional grid as f64 LE."""
from __future__ import annotations

import sys
from array import array
from typing import Any


def spectrum_frame(response: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    if "_spectrumTransport" not in response:
        return response, b""
    header = response.copy()
    transport = header.pop("_spectrumTransport")
    result = header["result"]
    measurements = result.get("measurements") or {}
    spectrum = measurements.get("spectrum") or {}
    if not isinstance(spectrum, dict):
        return header, b""
    intensity = spectrum.get("intensity")
    grid = spectrum.get("wavelengthNm")
    if (transport != "f64le" or not isinstance(intensity, list)
            or not 1024 <= len(intensity) <= 1_048_576
            or ("wavelengthNm" in spectrum and (not isinstance(grid, list) or len(grid) != len(intensity)))):
        return header, b""

    # build_spectrum_snapshot already materializes Python floats. Keep the
    # arrays owned by the snapshot intact for other consumers.
    try:
        samples = array("d", intensity)
        if grid is not None:
            samples.extend(grid)
    except (TypeError, ValueError, OverflowError):
        # Let the existing JSON validator reject malformed columns without
        # killing the sole writer used by every outstanding command.
        return header, b""
    if sys.byteorder != "little":
        samples.byteswap()
    columns = {k: v for k, v in spectrum.items() if k not in ("intensity", "wavelengthNm")}
    header["result"] = {**result, "measurements": {**measurements, "spectrum": columns}}
    header["spectrumF64LE"] = {"count": len(intensity), "grid": grid is not None}
    return header, samples.tobytes()
