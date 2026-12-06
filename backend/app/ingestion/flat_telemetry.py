"""
Example third-party integration: a flat key/value telemetry format with its own
names, units, string-typed numbers and placeholder values.

    {
      "dev": "WB-93", "seq": 4711, "subject": "P01", "ts_ms": 1767225600000,
      "pulse": "112", "breaths": 22, "ox_sat": 0.93,        # SpO₂ as a fraction
      "temp_f": 101.1,                                       # or temp_c
      "rmssd_s": 0.031,                                      # HRV in SECONDS
      "steps_5m": 0, "motion": "still", "rhythm": "sinus",
      "evt": "fall_suspected", "link_q": 0.92,               # fraction
      "gps": "19.0760,72.8777", "battery": "71%"             # unknown keys ignored
    }

Converted values are rounded to NEWS2 recording precision (whole numbers; one
decimal for temperature) so unit conversion cannot produce values such as
39.06 °C that fall between two scoring ranges.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping, Optional

from app.ingestion.base import AdapterError, VitalsSourceAdapter

_PLACEHOLDERS = {"", "-", "--", "na", "n/a", "nan", "null", "none", "err"}

_RHYTHMS = {"sinus": "NORMAL", "afib": "AFIB", "vtach": "VT", "vfib": "VF"}
_MOTION = {"still": "RESTING", "sit": "SEDENTARY", "walk": "ACTIVE", "run": "VIGOROUS"}
_EVENTS = {
    "": "NONE", "none": "NONE", "ok": "NONE",
    "fall_suspected": "POSSIBLE_FALL", "fall": "CONFIRMED_FALL",
}


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or _text(value).lower() in _PLACEHOLDERS:
        return None
    try:
        number = float(_text(value))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _round(value: Optional[float], step: str = "1") -> Optional[float]:
    if value is None:
        return None
    return float(Decimal(str(value)).quantize(Decimal(step), rounding=ROUND_HALF_UP))


def _fraction(payload: Mapping[str, Any], key: str) -> Optional[float]:
    value = _number(payload.get(key))
    if value is None:
        return None
    if not 0.0 <= value <= 1.0:
        raise AdapterError(f"{key} must be a fraction between 0 and 1, got {value}")
    return value * 100.0


class FlatTelemetryAdapter(VitalsSourceAdapter):
    name = "flat-telemetry"

    def to_fields(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        device, patient, seq = (_text(payload.get(k)) for k in ("dev", "subject", "seq"))
        if not (device and patient and seq):
            raise AdapterError("dev, subject and seq are required")

        event = _text(payload.get("evt")).lower()
        if event not in _EVENTS:
            raise AdapterError(f"unrecognised event code '{event}'")

        temp = _number(payload.get("temp_c"))
        if temp is None:
            fahrenheit = _number(payload.get("temp_f"))
            temp = None if fahrenheit is None else (fahrenheit - 32.0) * 5.0 / 9.0

        rmssd_s = _number(payload.get("rmssd_s"))
        steps_5m = _number(payload.get("steps_5m"))
        rhythm = _text(payload.get("rhythm")).lower()
        motion = _text(payload.get("motion")).lower()
        latitude, longitude = self._position(payload.get("gps"))

        fields = {
            "reading_id":       f"{device}-{seq}",
            "patient_id":       patient,
            "session_id":       f"{device}-{patient}",
            "timestamp":        self._timestamp(payload.get("ts_ms")),
            "heart_rate":       _round(_number(payload.get("pulse"))),
            "respiratory_rate": _round(_number(payload.get("breaths"))),
            "spo2":             _round(_fraction(payload, "ox_sat")),
            "body_temperature": _round(temp, "0.1"),
            "hrv_ms":           _round(None if rmssd_s is None else rmssd_s * 1000.0),
            "steps_per_hour":   None if steps_5m is None else steps_5m * 12.0,
            "ecg_rhythm":       _RHYTHMS.get(rhythm, "UNKNOWN") if rhythm else None,
            "activity_context": _MOTION.get(motion),
            "fall_event":       _EVENTS[event],
            "signal_quality":   _fraction(payload, "link_q"),
            "latitude":         latitude,
            "longitude":        longitude,
            "location_stale":   latitude is None,
            "source":           f"{self.name}:{device}",
        }
        measured = ("heart_rate", "respiratory_rate", "spo2", "body_temperature",
                    "hrv_ms", "ecg_rhythm")
        if fields["fall_event"] == "NONE" and all(fields[k] is None for k in measured):
            # Usually means the vendor renamed their keys; fail loudly.
            raise AdapterError("payload contains no recognised measurement or event")
        return fields

    @staticmethod
    def _timestamp(value: Any) -> datetime:
        millis = _number(value)
        if millis is None or millis < 1e11:          # rejects seconds sent as ms
            raise AdapterError("ts_ms must be a Unix timestamp in milliseconds")
        try:
            return datetime.fromtimestamp(millis / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise AdapterError(f"ts_ms out of range: {value}") from exc

    @staticmethod
    def _position(value: Any) -> tuple[Optional[float], Optional[float]]:
        parts = _text(value).split(",")
        if len(parts) != 2:
            return None, None
        latitude, longitude = _number(parts[0]), _number(parts[1])
        if latitude is None or longitude is None:
            return None, None
        return latitude, longitude
