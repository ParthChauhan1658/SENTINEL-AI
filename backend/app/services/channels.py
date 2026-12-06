"""
Per-patient / per-ward enabling of escalation channels.

Each service that reaches the outside world asks `channel_disabled()` before
doing so, so every caller (CRITICAL, HIGH, fall protocol, EMS voice fallback)
obeys the same setting. If configuration cannot be read, ConfigService returns
the last known value or the defaults, in which every channel is enabled.
"""

from __future__ import annotations

import logging
from typing import Optional

from app.models.escalation import ActionResult, ActionStatus
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

SMS = "sms"
VOICE = "voice"
EMAIL = "email"
FCM = "fcm"
EMS = "ems"
CALENDLY = "calendly"


async def is_enabled(config_service: Optional[ConfigService], patient_id: str, channel: str) -> bool:
    if config_service is None:
        return True
    resolved = await config_service.resolve(patient_id)
    return getattr(resolved.config.channels, channel)


async def channel_disabled(
    config_service: Optional[ConfigService], patient_id: str, channel: str, action_type: str
) -> Optional[ActionResult]:
    """A SKIPPED result if the channel is switched off for this patient, else None."""
    if await is_enabled(config_service, patient_id, channel):
        return None
    logger.info("Channel %s disabled by configuration for patient %s", channel, patient_id)
    return ActionResult(
        action_type=action_type,
        status=ActionStatus.SKIPPED,
        latency_ms=0,
        detail=f"Channel '{channel}' disabled by configuration",
    )
