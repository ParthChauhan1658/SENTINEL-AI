"""
The ingestion boundary.

Every data source — whatever its shape, field names or units — is turned into a
`VitalReading` by a `VitalsSourceAdapter`. Nothing downstream of this interface
knows where a reading came from, so a new integration (a wearable vendor, an
HL7 v2 / FHIR feed) is a new adapter, not a change to the pipeline.

Adapter contract:
  * Output uses VitalReading's field names and canonical units
    (bpm, /min, % SpO₂, °C, ms, steps per hour).
  * A measurement that is absent or unreadable becomes None, never 0.
  * A payload that cannot be trusted as a whole (no patient, no timestamp, wrong
    units, an unrecognised fall code) raises AdapterError. Guessing is worse
    than rejecting: a wrong value is scored as if it were real.
  * Clinical plausibility is NOT checked here; the SignalProcessor does that.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar, Mapping

from pydantic import ValidationError

from app.models.vitals import VitalReading


class AdapterError(ValueError):
    """The payload cannot be converted into a trustworthy VitalReading."""


class VitalsSourceAdapter(ABC):
    name: ClassVar[str]

    def normalize(self, payload: Mapping[str, Any]) -> VitalReading:
        """Convert one source record into a VitalReading, or raise AdapterError."""
        if not hasattr(payload, "get"):
            raise AdapterError(f"{self.name}: payload must be a key/value object")
        try:
            return VitalReading.model_validate(self.to_fields(payload))
        except ValidationError as exc:
            raise AdapterError(f"{self.name}: {exc}") from exc

    @abstractmethod
    def to_fields(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Map the source record onto VitalReading field names and units."""
