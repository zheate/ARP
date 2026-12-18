"""Encode strict JSON lines while preserving finite sample bytes.

Only ordinary JSON values in the shared fixed-notation float range use the
native encoder. Everything else retains the standard-library implementation.
"""
from __future__ import annotations

import json
import math
from typing import Any

try:
    import orjson as _orjson
except ImportError:
    _orjson = None


_MIN_BULK_SPECTRUM_SAMPLES = 1024


def _has_bulk_spectrum(response: Any) -> bool:
    if type(response) is not dict or type(response.get("result")) is not dict:
        return False
    result = response["result"]
    # The compatibility walk costs more than it saves for a PD history made
    # of many small dictionaries. Keep these mixed/full responses on stdlib.
    pd = result.get("pd")
    if type(pd) is dict:
        points = pd.get("points")
        if type(points) in (list, tuple) and points:
            return False
    measurements = result.get("measurements")
    if type(measurements) is dict:
        spectrum = measurements.get("spectrum")
        if type(spectrum) is dict:
            values = spectrum.get("intensity")
            if type(values) in (list, tuple) and len(values) >= _MIN_BULK_SPECTRUM_SAMPLES:
                return True
    spectra = result.get("spectra")
    return type(spectra) in (list, tuple) and any(
        type(spectrum) is dict
        and type(spectrum.get("intensity")) in (list, tuple)
        and len(spectrum["intensity"]) >= _MIN_BULK_SPECTRUM_SAMPLES
        for spectrum in spectra
    )


def _native_values_compatible(response: Any) -> bool:
    pending = [response]
    seen_containers: set[int] = set()
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind is float:
            # Both pinned encoders use identical fixed notation here, including
            # negative zero. Scientific notation and nonfinite values fall back.
            if not (value == 0.0 or 0.0001 <= abs(value) < 1e16):
                return False
        elif kind is dict:
            identity = id(value)
            if identity in seen_containers or any(type(key) is not str for key in value):
                return False
            seen_containers.add(identity)
            pending.extend(value.values())
        elif kind is list or kind is tuple:
            identity = id(value)
            if identity in seen_containers:
                return False
            seen_containers.add(identity)
            pending.extend(value)
        elif kind not in (str, int, bool, type(None)):
            return False
    return True


def _replace_nonfinite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _replace_nonfinite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_replace_nonfinite(item) for item in value]
    return value


def _strict_line(response: Any) -> bytes:
    return (json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def encode_response(response: Any) -> bytes:
    if _orjson is not None and _has_bulk_spectrum(response) and _native_values_compatible(response):
        try:
            return _orjson.dumps(response, option=_orjson.OPT_APPEND_NEWLINE)
        except _orjson.JSONEncodeError:
            # Preserve stdlib handling of large integers, surrogate strings,
            # nesting limits and any other unsupported native input.
            pass
    try:
        return _strict_line(response)
    except ValueError as exc:
        # Only copy the payload on exceptional readings. A bare NaN or
        # Infinity would terminate the desktop's serde_json response reader.
        if not str(exc).startswith("Out of range float values"):
            raise
        return _strict_line(_replace_nonfinite(response))
