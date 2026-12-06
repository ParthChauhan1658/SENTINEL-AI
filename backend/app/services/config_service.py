"""
Resolves the configuration that applies to a patient at runtime.

    built-in defaults → hospital → patient's ward → patient

Results are cached briefly so scoring does not query the database on every
reading. API writes invalidate the cache immediately; the TTL bounds staleness
when several backend instances share a database.

If the database is unreachable the last successfully resolved configuration is
kept; a patient never seen before gets the built-in defaults. Scoring never stops
because configuration could not be read.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

from app.db.config_repository import (
    HOSPITAL,
    HOSPITAL_SCOPE_ID,
    PATIENT,
    WARD,
    ConfigRepository,
)
from app.models.clinical_config import (
    DEFAULT_CONFIG,
    ClinicalConfig,
    ConfigOverrides,
    apply_overrides,
)

logger = logging.getLogger(__name__)

CONFIG_CACHE_TTL_SECONDS = 30.0
DEFAULTS_LABEL = "defaults"


@dataclass(frozen=True)
class ResolvedConfig:
    config: ClinicalConfig
    layers: tuple[str, ...] = ()        # e.g. ("hospital@2", "ward:icu@1")
    ward_id: Optional[str] = None
    degraded: bool = False              # True when the database could not be read

    @property
    def label(self) -> str:
        """Short provenance string recorded in the audit log."""
        text = ",".join(self.layers) or DEFAULTS_LABEL
        return f"{text} (stale/fallback)" if self.degraded else text


class ConfigService:
    def __init__(
        self, repository: ConfigRepository, ttl_seconds: float = CONFIG_CACHE_TTL_SECONDS
    ) -> None:
        self.repository = repository
        self.ttl_seconds = ttl_seconds
        self._cache: dict[str, tuple[float, ResolvedConfig]] = {}

    def invalidate(self) -> None:
        # Expire rather than drop, so a database outage can still use the last values.
        self._cache = {pid: (0.0, value) for pid, (_, value) in self._cache.items()}

    async def resolve(self, patient_id: str) -> ResolvedConfig:
        cached = self._cache.get(patient_id)
        now = time.monotonic()
        if cached and cached[0] > now:
            return cached[1]
        try:
            resolved = await self._load(patient_id)
        except Exception as exc:
            logger.error("Could not load configuration for %s: %s", patient_id, exc)
            previous = cached[1] if cached else ResolvedConfig(DEFAULT_CONFIG)
            resolved = ResolvedConfig(
                previous.config, previous.layers, previous.ward_id, degraded=True
            )
        self._cache[patient_id] = (now + self.ttl_seconds, resolved)
        return resolved

    async def _load(self, patient_id: str) -> ResolvedConfig:
        ward_id = await self.repository.get_ward(patient_id)
        scopes = [(HOSPITAL, HOSPITAL_SCOPE_ID, HOSPITAL)]
        if ward_id:
            scopes.append((WARD, ward_id, f"{WARD}:{ward_id}"))
        scopes.append((PATIENT, patient_id, PATIENT))

        config = DEFAULT_CONFIG
        layers: list[str] = []
        for scope, scope_id, name in scopes:
            row = await self.repository.get(scope, scope_id)
            if row is None:
                continue
            try:
                config = apply_overrides(config, ConfigOverrides.model_validate(row.overrides))
            except ValueError as exc:
                logger.error("Ignoring invalid stored configuration %s %s: %s", scope, scope_id, exc)
                continue
            layers.append(f"{name}@{row.revision}")
        return ResolvedConfig(config, tuple(layers), ward_id)
