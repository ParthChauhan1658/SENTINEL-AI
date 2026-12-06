"""
Contacts added at runtime (Redis) must be alerted alongside env contacts.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio

from app.core.redis_client import RedisClient
from app.services import notification_service as ns
from app.services.contacts import EMAILS_KEY, NUMBERS_KEY, env_contacts
from app.services.notification_service import NotificationService
from tests.test_escalation_engine import _make_assessment, _make_processed, _make_reasoning


@pytest_asyncio.fixture
async def redis_client():
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield RedisClient(client=fake)
    await fake.aclose()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("EMERGENCY_CONTACT_NUMBERS", "+100, #+999 ,+200")
    monkeypatch.setenv("EMERGENCY_CONTACT_EMAILS", "env@example.com")


@pytest.fixture
def sent(monkeypatch):
    """Capture outbound HTTP posts instead of sending them."""
    calls: list[dict] = []

    async def fake_post(self, url, **kwargs):
        calls.append({"url": url, **kwargs})
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(ns.httpx.AsyncClient, "post", fake_post)
    return calls


def _service(redis_client):
    return NotificationService(
        twilio_account_sid="AC", twilio_auth_token="t", twilio_from_number="+1",
        resend_api_key="re", redis_client=redis_client,
    )


def test_env_contacts_skips_disabled(env):
    assert env_contacts("EMERGENCY_CONTACT_NUMBERS") == ["+100", "+200"]


@pytest.mark.asyncio
async def test_recipients_merge_env_and_redis_deduplicated(env, redis_client):
    rc = await redis_client.get_client()
    await rc.rpush(NUMBERS_KEY, "+200", "+300")
    await rc.rpush(EMAILS_KEY, "ui@example.com", "env@example.com")
    svc = _service(redis_client)

    assert await svc.phone_recipients() == ["+100", "+200", "+300"]
    assert await svc.email_recipients() == ["env@example.com", "ui@example.com"]


@pytest.mark.asyncio
async def test_contact_added_after_startup_receives_sms_and_email(env, redis_client, sent):
    svc = _service(redis_client)          # constructed BEFORE the UI adds anyone
    rc = await redis_client.get_client()
    await rc.rpush(NUMBERS_KEY, "+300")
    await rc.rpush(EMAILS_KEY, "ui@example.com")

    args = (_make_processed(), _make_assessment(), _make_reasoning())
    await svc.send_critical_sms(*args)
    await svc.send_critical_email(*args)

    assert [c["data"]["To"] for c in sent if "data" in c] == ["+100", "+200", "+300"]
    assert [c["json"]["to"][0] for c in sent if "json" in c] == ["env@example.com", "ui@example.com"]


@pytest.mark.asyncio
async def test_redis_failure_still_alerts_env_contacts(env):
    broken = MagicMock()
    broken.get_client = AsyncMock(side_effect=ConnectionError("down"))
    assert await _service(broken).phone_recipients() == ["+100", "+200"]
