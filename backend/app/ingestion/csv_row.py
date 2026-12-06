"""
The 28-column synthetic dataset CSV (used by the DataSimulator).
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Optional

from app.ingestion.base import VitalsSourceAdapter

# ── ECG rhythm mapping (dataset values → ECGRhythm enum) ─────────────────────
_ECG_MAP: dict[str, str] = {
    "NORMAL_SINUS": "NORMAL",
    "NORMAL":       "NORMAL",
    "AFIB":         "AFIB",
    "VT":           "VT",
    "VF":           "VF",
    "TACHYCARDIA":  "UNKNOWN",
    "BRADYCARDIA":  "UNKNOWN",
    "STEMI_PATTERN":"UNKNOWN",
    "PVC":          "UNKNOWN",
    "UNKNOWN":      "UNKNOWN",
}

# Activity level mapping (dataset values → ActivityLevel enum)
_ACTIVITY_MAP: dict[str, str] = {
    "RESTING":   "RESTING",
    "SEDENTARY": "SEDENTARY",
    "LIGHT":     "RESTING",    # dataset uses LIGHT → closest enum value
    "ACTIVE":    "ACTIVE",
    "MODERATE":  "ACTIVE",     # dataset uses MODERATE → closest enum value
    "VIGOROUS":  "VIGOROUS",
}


class CsvRowAdapter(VitalsSourceAdapter):
    name = "csv"

    def __init__(self, patient_id: Optional[str] = None) -> None:
        self.patient_id = patient_id        # replaces the CSV's patient_id when set

    def to_fields(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Map CSV column names → VitalReading internal field names."""
        row = payload

        def safe(val):
            if val is None:
                return None
            try:
                if isinstance(val, float) and math.isnan(val):
                    return None
            except TypeError:
                pass
            return val

        def safe_float(val) -> Optional[float]:
            v = safe(val)
            if v is None:
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        def safe_bool(val) -> bool:
            v = safe(val)
            if v is None:
                return False
            if isinstance(v, bool):
                return v
            if isinstance(v, str):
                return v.strip().lower() in ("true", "1", "yes")
            return bool(v)

        # ECG rhythm: map dataset values to ECGRhythm enum values
        raw_ecg = safe(row.get("ecg_rhythm"))
        ecg_rhythm = None
        if raw_ecg is not None:
            ecg_rhythm = _ECG_MAP.get(str(raw_ecg).strip().upper(), "UNKNOWN")

        # Activity level: map dataset values to ActivityLevel enum values
        raw_activity = safe(row.get("activity_level"))
        activity_context = None
        if raw_activity is not None:
            activity_context = _ACTIVITY_MAP.get(str(raw_activity).strip().upper(), "RESTING")

        # Fall event: default to NONE
        raw_fall = safe(row.get("fall_event"))
        fall_event = "NONE"
        if raw_fall is not None:
            fall_str = str(raw_fall).strip().upper()
            if fall_str in ("POSSIBLE_FALL", "CONFIRMED_FALL"):
                fall_event = fall_str

        fields = {
            "reading_id":          str(safe(row.get("reading_id")) or ""),
            "patient_id":          str(safe(row.get("patient_id")) or ""),
            "session_id":          str(safe(row.get("session_id")) or ""),
            "timestamp":           safe(row.get("timestamp")),
            # Vitals — internal names
            "heart_rate":          safe_float(row.get("heart_rate_bpm")),
            "respiratory_rate":    safe_float(row.get("respiratory_rate")),
            "spo2":                safe_float(row.get("spo2_percent")),
            "ecg_rhythm":          ecg_rhythm,
            "ecg_st_deviation_mm": safe_float(row.get("ecg_st_deviation_mm")),
            "ecg_qtc_ms":          safe_float(row.get("ecg_qtc_ms")),
            "body_temperature":    safe_float(row.get("temperature_celsius")),
            "sleep_efficiency":    safe_float(row.get("sleep_efficiency_pct")),
            "deep_sleep_pct":      safe_float(row.get("deep_sleep_pct")),
            "rem_pct":             safe_float(row.get("rem_pct")),
            "hrv_ms":              safe_float(row.get("hrv_rmssd_ms")),
            "stress_score":        safe_float(row.get("stress_score")),
            "fall_event":          fall_event,
            "steps_per_hour":      safe_float(row.get("steps_per_hour")),
            "activity_context":    activity_context,
            # Patient metadata
            "age":                 safe(row.get("age")),
            "gender":              safe(row.get("gender")),
            "weight_kg":           safe_float(row.get("weight_kg")),
            "has_chronic_condition": safe_bool(row.get("has_chronic_condition")),
            # Location
            "latitude":            safe_float(row.get("latitude")),
            "longitude":           safe_float(row.get("longitude")),
            "location_stale":      safe_bool(row.get("location_stale")),
            # Source
            "source":              str(safe(row.get("source")) or "synthetic_dataset"),
            "signal_quality":      safe_float(row.get("signal_quality_pct")),
        }
        if self.patient_id:
            fields["patient_id"] = self.patient_id
        return fields
