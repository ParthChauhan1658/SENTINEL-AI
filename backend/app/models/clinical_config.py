"""
Clinical scoring configuration — what a hospital, ward or patient may tune.

`ClinicalConfig` is the fully-resolved configuration used at runtime. Its
defaults reproduce SENTINEL's original hardcoded behaviour exactly.

`ConfigOverrides` is what gets stored per scope: only the parts that differ.
Layers are applied in order  defaults → hospital → ward → patient:
  * sl1_thresholds — a vital's whole band list is replaced
  * band_cutoffs   — replaced as a set (so cutoffs can never become unordered)
  * sl3_criteria   — merged field by field
  * channels       — merged channel by channel
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.core.constants import (
    SHAL_ELEVATED_MAX,
    SHAL_HIGH_MAX,
    SHAL_NOMINAL_MAX,
    SHAL_WARNING_MAX,
)

VitalName = Literal[
    "heart_rate", "respiratory_rate", "spo2", "body_temperature", "hrv_ms"
]


class _Strict(BaseModel):
    # A misspelt key must be an error, never a silently ignored clinical setting.
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)


# ── SL1 ───────────────────────────────────────────────────────────────────────

class ValueRange(_Strict):
    """An interval; every bound that is set must hold."""
    gt: Optional[float] = None
    gte: Optional[float] = None
    lt: Optional[float] = None
    lte: Optional[float] = None

    @model_validator(mode="after")
    def _check(self) -> "ValueRange":
        lows = [b for b in (self.gt, self.gte) if b is not None]
        highs = [b for b in (self.lt, self.lte) if b is not None]
        if not lows and not highs:
            raise ValueError("a range needs at least one bound")
        if len(lows) > 1 or len(highs) > 1:
            raise ValueError("use only one lower and one upper bound per range")
        if lows and highs and lows[0] > highs[0]:
            raise ValueError("lower bound is above upper bound")
        return self

    def contains(self, value: float) -> bool:
        return (
            (self.gt is None or value > self.gt)
            and (self.gte is None or value >= self.gte)
            and (self.lt is None or value < self.lt)
            and (self.lte is None or value <= self.lte)
        )


class ScoreBand(_Strict):
    points: int = Field(ge=1, le=3)          # NEWS2 scale; SL1 normalisation assumes max 3
    ranges: list[ValueRange] = Field(min_length=1)


def _band(points: int, *ranges: dict) -> ScoreBand:
    return ScoreBand(points=points, ranges=[ValueRange(**r) for r in ranges])


def default_sl1_thresholds() -> dict[str, list[ScoreBand]]:
    """
    NEWS2-derived table. Ranges are contiguous: the published integer bands
    (e.g. SpO2 92-93, 94-95) are read as continuous intervals, so a fractional
    reading such as 91.5 falls in the band above its integer floor instead of
    between two bands. Readings that are whole numbers (or temperatures to
    0.1 C) score exactly as before.
    """
    return {
        "heart_rate": [
            _band(3, {"lte": 40}, {"gt": 130}),
            _band(2, {"gt": 110, "lte": 130}),
            _band(1, {"gt": 40, "lte": 50}, {"gt": 90, "lte": 110}),
        ],
        "respiratory_rate": [
            _band(3, {"lte": 8}),
            _band(2, {"gte": 25}),
            _band(1, {"gt": 8, "lt": 12}, {"gt": 20, "lt": 25}),
        ],
        "spo2": [
            _band(3, {"lte": 91}),
            _band(2, {"gt": 91, "lte": 93}),
            _band(1, {"gt": 93, "lte": 95}),
        ],
        "body_temperature": [
            _band(3, {"lte": 35.0}),
            _band(2, {"gt": 39.0}),
            _band(1, {"gt": 35.0, "lte": 36.0}, {"gt": 38.0, "lte": 39.0}),
        ],
        "hrv_ms": [
            _band(3, {"lt": 25}),
            _band(2, {"gte": 25, "lt": 40}),
            _band(1, {"gte": 40, "lt": 55}),
        ],
    }


# ── SL3 ───────────────────────────────────────────────────────────────────────

class SirsCriteria(_Strict):
    hr_gt: float = 90
    temp_gt: float = 38.0
    rr_gt: float = 20


class HypoxicCriteria(_Strict):
    spo2_lt: float = 94
    hr_gt: float = 95
    rr_gt: float = 20


class ShockCriteria(_Strict):
    hr_gt: float = 100
    hrv_lt: float = 30


class AutonomicCriteria(_Strict):
    hrv_lt: float = 25
    hr_gt: float = 100
    stress_gt: float = 80


class RespiratoryFailureCriteria(_Strict):
    spo2_lte: float = 91
    rr_gte: float = 25
    rr_lte: float = 8


class MultiSystemCriteria(_Strict):
    min_abnormal_vitals: int = Field(default=4, ge=1, le=5)


class QsofaCriteria(_Strict):
    rr_gte: float = 22
    hrv_lt: float = 30
    mentation_hrv_lt: float = 25
    mentation_stress_gt: float = 85
    min_score: int = Field(default=2, ge=1, le=3)


class SL3Criteria(_Strict):
    sirs: SirsCriteria = SirsCriteria()
    hypoxic: HypoxicCriteria = HypoxicCriteria()
    shock: ShockCriteria = ShockCriteria()
    autonomic: AutonomicCriteria = AutonomicCriteria()
    respiratory_failure: RespiratoryFailureCriteria = RespiratoryFailureCriteria()
    multi_system: MultiSystemCriteria = MultiSystemCriteria()
    qsofa: QsofaCriteria = QsofaCriteria()


# ── Bands ─────────────────────────────────────────────────────────────────────

class BandCutoffs(_Strict):
    """Inclusive upper score of each band; anything above high_max is CRITICAL."""
    nominal_max: float = Field(default=SHAL_NOMINAL_MAX, ge=0, lt=100)
    elevated_max: float = Field(default=SHAL_ELEVATED_MAX, ge=0, lt=100)
    warning_max: float = Field(default=SHAL_WARNING_MAX, ge=0, lt=100)
    high_max: float = Field(default=SHAL_HIGH_MAX, ge=0, lt=100)

    @model_validator(mode="after")
    def _increasing(self) -> "BandCutoffs":
        if not self.nominal_max < self.elevated_max < self.warning_max < self.high_max:
            raise ValueError("cutoffs must be strictly increasing")
        return self


class CompleteBandCutoffs(BandCutoffs):
    """Override form: all four cutoffs are required."""
    nominal_max: float = Field(ge=0, lt=100)
    elevated_max: float = Field(ge=0, lt=100)
    warning_max: float = Field(ge=0, lt=100)
    high_max: float = Field(ge=0, lt=100)


# ── Escalation channels ───────────────────────────────────────────────────────

class ChannelSettings(_Strict):
    """Which outbound channels escalations may use."""
    sms: bool = True
    voice: bool = True
    email: bool = True
    fcm: bool = True
    ems: bool = True
    calendly: bool = True


# ── Effective configuration and overrides ─────────────────────────────────────

class ClinicalConfig(_Strict):
    sl1_thresholds: dict[VitalName, list[ScoreBand]] = Field(
        default_factory=default_sl1_thresholds
    )
    sl3_criteria: SL3Criteria = SL3Criteria()
    band_cutoffs: BandCutoffs = BandCutoffs()
    channels: ChannelSettings = ChannelSettings()

    def score_vital(self, vital: str, value: float) -> int:
        """First matching band wins; no match scores 0."""
        for band in self.sl1_thresholds.get(vital, ()):
            if any(r.contains(value) for r in band.ranges):
                return band.points
        return 0


class ConfigOverrides(_Strict):
    sl1_thresholds: Optional[dict[VitalName, list[ScoreBand]]] = None
    sl3_criteria: Optional[dict[str, dict[str, float]]] = None
    band_cutoffs: Optional[CompleteBandCutoffs] = None
    channels: Optional[dict[str, StrictBool]] = None
    # Must be true to save a config that leaves a patient with no way to be alerted.
    all_channels_disabled_confirmed: Optional[StrictBool] = None

    @model_validator(mode="after")
    def _valid_against_defaults(self) -> "ConfigOverrides":
        apply_overrides(ClinicalConfig(), self)      # rejects unknown syndromes / fields
        return self

    def to_storage(self) -> dict:
        return self.model_dump(mode="json", exclude_none=True)


DEFAULT_CONFIG = ClinicalConfig()

# Channels that actually reach a person or service. Calendly only books a follow-up.
ALERT_CHANNELS = ("sms", "voice", "email", "fcm", "ems")


def has_no_alert_channel(layers: list[ConfigOverrides]) -> bool:
    """True if, with these layers applied over the defaults, nothing can raise an alert."""
    config = DEFAULT_CONFIG
    for layer in layers:
        config = apply_overrides(config, layer)
    return not any(getattr(config.channels, name) for name in ALERT_CHANNELS)


def apply_overrides(base: ClinicalConfig, overrides: ConfigOverrides) -> ClinicalConfig:
    data = base.model_dump()
    if overrides.sl1_thresholds is not None:
        for vital, bands in overrides.sl1_thresholds.items():
            data["sl1_thresholds"][vital] = [b.model_dump() for b in bands]
    if overrides.sl3_criteria is not None:
        for syndrome, fields in overrides.sl3_criteria.items():
            if syndrome not in data["sl3_criteria"]:
                raise ValueError(f"unknown syndrome '{syndrome}'")
            data["sl3_criteria"][syndrome].update(fields)
    if overrides.channels is not None:
        data["channels"].update(overrides.channels)
    if overrides.band_cutoffs is not None:
        data["band_cutoffs"] = overrides.band_cutoffs.model_dump()
    return ClinicalConfig.model_validate(data)
