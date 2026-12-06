"""
Emergency contact resolution — the single source of truth for "who gets alerted".

Contacts come from two places:
  * environment variables (deployment-time configuration)
  * Redis lists written by the Settings API (runtime additions)

Both are merged and de-duplicated, preserving order (environment first).
A Redis failure never blocks alerting: the environment contacts are still returned.
"""

from __future__ import annotations

import logging
import os
from typing import Iterable, Optional

from app.core.redis_client import RedisClient

logger = logging.getLogger(__name__)

NUMBERS_ENV = "EMERGENCY_CONTACT_NUMBERS"
EMAILS_ENV = "EMERGENCY_CONTACT_EMAILS"
NUMBERS_KEY = "sentinel:emergency_numbers"
EMAILS_KEY = "sentinel:emergency_emails"


def env_contacts(variable: str) -> list[str]:
    """Parse a comma-separated env var. Entries prefixed with '#' are disabled."""
    return [
        item.strip() for item in os.getenv(variable, "").split(",")
        if item.strip() and not item.strip().startswith("#")
    ]


async def redis_contacts(redis: RedisClient, key: str) -> list[str]:
    client = await redis.get_client()
    items = await client.lrange(key, 0, -1)
    return [i.decode() if isinstance(i, bytes) else i for i in items]


def merge(*sources: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(item for source in sources for item in source if item))


async def resolve_contacts(
    redis: Optional[RedisClient], base: list[str], key: str
) -> list[str]:
    """Merge `base` (env / injected) with the Redis list stored at `key`."""
    if redis is None:
        return merge(base)
    try:
        return merge(base, await redis_contacts(redis, key))
    except Exception as exc:
        logger.error(
            "Could not read contacts from Redis (%s) — alerting env contacts only: %s",
            key, exc,
        )
        return merge(base)
