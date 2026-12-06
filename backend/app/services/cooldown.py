"""
Alert cooldown / de-duplication, stored in Redis with a TTL.

Rules (per patient):
  * HIGH is suppressed while a HIGH or CRITICAL cooldown is active.
  * CRITICAL is suppressed while a CRITICAL cooldown is active. A HIGH cooldown
    never suppresses CRITICAL (the patient got worse).
  * A hard override type that has not been alerted inside the window always
    fires, even during a CRITICAL cooldown — e.g. VT appearing after an SpO₂
    alert is new clinical information, not a repeat.
  * FALL is tracked separately, so a band cooldown never swallows a fall.

The window is fixed from the moment an alert fires: suppressed readings do not
extend it, so a patient who stays critical is re-alerted when it expires.
Redis errors fail open (the alert fires).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from app.core.constants import (
    ALERT_COOLDOWN_DEFAULT_SECONDS,
    ALERT_COOLDOWN_ENV,
    ALERT_COOLDOWN_KEY,
)
from app.core.redis_client import RedisClient

logger = logging.getLogger(__name__)

CRITICAL = "CRITICAL"
HIGH = "HIGH"
FALL = "FALL"


def configured_window_seconds() -> int:
    raw = os.getenv(ALERT_COOLDOWN_ENV, "").strip()
    if not raw:
        return ALERT_COOLDOWN_DEFAULT_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        logger.error(
            "Invalid %s=%r — using %ds", ALERT_COOLDOWN_ENV, raw, ALERT_COOLDOWN_DEFAULT_SECONDS
        )
        return ALERT_COOLDOWN_DEFAULT_SECONDS


@dataclass
class CooldownClaim:
    """Permission to fire. `keys` are the cooldown keys this claim created."""
    keys: list[str] = field(default_factory=list)


class AlertCooldown:
    def __init__(self, redis_client: RedisClient, window_seconds: Optional[int] = None) -> None:
        self.redis = redis_client
        self.window_seconds = (
            configured_window_seconds() if window_seconds is None else window_seconds
        )

    async def claim(
        self,
        patient_id: str,
        level: str,
        override_type: Optional[str] = None,
        covers_fall: bool = False,
    ) -> Optional[CooldownClaim]:
        """
        Atomically claim the right to escalate. Returns None if suppressed.
        `covers_fall` marks a CRITICAL dispatch that already handles a fall event.
        """
        if self.window_seconds <= 0:
            return CooldownClaim()

        claim = CooldownClaim()
        try:
            client = await self.redis.get_client()

            async def take(suffix: str) -> bool:
                key = ALERT_COOLDOWN_KEY.format(patient_id=patient_id, level=suffix)
                created = await client.set(key, "1", ex=self.window_seconds, nx=True)
                if created:
                    claim.keys.append(key)
                return bool(created)

            if level == HIGH:
                critical = ALERT_COOLDOWN_KEY.format(patient_id=patient_id, level=CRITICAL)
                if await client.exists(critical) or not await take(HIGH):
                    return None
            elif level == CRITICAL:
                if override_type:
                    if not await take(f"{CRITICAL}:{override_type}"):
                        return None
                    await take(CRITICAL)
                elif not await take(CRITICAL):
                    return None
                if covers_fall:
                    await take(FALL)
            elif not await take(level):
                return None
            return claim
        except Exception as exc:
            logger.error("Cooldown check failed for %s — escalating anyway: %s", patient_id, exc)
            return claim

    async def release(self, claim: CooldownClaim) -> None:
        """Undo a claim, e.g. when every notification attempt failed."""
        if not claim.keys:
            return
        try:
            client = await self.redis.get_client()
            await client.delete(*claim.keys)
        except Exception as exc:
            logger.error("Could not release cooldown %s: %s", claim.keys, exc)
