"""
FCM device-token registration and push delivery.
"""

from __future__ import annotations

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.api.auth import CurrentUser, get_current_user
from app.api.routes import settings as settings_routes
from app.core.redis_client import RedisClient
from app.core.security import Role
from app.models.escalation import ActionStatus
from app.services.notification_service import NotificationService
from tests.test_escalation_engine import _make_assessment, _make_processed


@pytest_asyncio.fixture
async def redis_client():
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield RedisClient(client=fake)
    await fake.aclose()


@pytest_asyncio.fixture
async def api(redis_client):
    app = FastAPI()
    app.include_router(settings_routes.router)
    app.state.redis_client = redis_client
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(1, "a@x", "A", Role.ADMIN)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
async def test_register_token_stores_under_device_key(api, redis_client):
    resp = await api.post("/api/v1/settings/fcm-token", json={"patient_id": "P001", "device_token": "tok-1"})
    assert resp.status_code == 200
    rc = await redis_client.get_client()
    assert await rc.get("device:P001:fcm_token") == "tok-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"patient_id": "P001", "device_token": "   "},
    {"patient_id": "P:*", "device_token": "tok"},
    {"patient_id": "P001"},
])
async def test_register_token_rejects_bad_input(api, body):
    assert (await api.post("/api/v1/settings/fcm-token", json=body)).status_code == 422


@pytest.mark.asyncio
async def test_push_is_sent_to_registered_token(api, redis_client, monkeypatch):
    monkeypatch.setenv("FIREBASE_CREDENTIALS_JSON", '{"project_id": "demo"}')
    await api.post("/api/v1/settings/fcm-token", json={"patient_id": "P001", "device_token": "tok-9"})

    service = NotificationService(redis_client=redis_client)

    async def fake_access_token(_creds):
        return "access", "demo"

    sent = {}
    real_post = httpx.AsyncClient.post

    async def fake_post(self, url, **kwargs):
        if "fcm.googleapis.com" not in str(url):
            return await real_post(self, url, **kwargs)
        sent.update(kwargs["json"]["message"])
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(service, "_get_fcm_access_token", fake_access_token)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await service.send_fcm_push(_make_processed(), _make_assessment())
    assert result.status == ActionStatus.SUCCESS
    assert sent["token"] == "tok-9"


@pytest.mark.asyncio
async def test_push_skipped_without_token(redis_client, monkeypatch):
    monkeypatch.setenv("FIREBASE_CREDENTIALS_JSON", "{}")
    result = await NotificationService(redis_client=redis_client).send_fcm_push(
        _make_processed(), _make_assessment()
    )
    assert result.status == ActionStatus.SKIPPED
