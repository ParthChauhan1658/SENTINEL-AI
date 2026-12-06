"""
Authentication, the role matrix and CORS.
"""

from __future__ import annotations

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.websockets import WebSocketDisconnect

from app.core.redis_client import RedisClient
from app.core.security import (
    Role,
    cors_allowed_origins,
    create_access_token,
    hash_password,
    jwt_secret,
    verify_password,
)
from app.db.database import Base
from app.db.user_repository import UserRepository, bootstrap_admin
from app.main import app

PASSWORD = "correct-horse-battery"
PUBLIC = {("GET", "/health"), ("POST", "/api/v1/auth/login")}


@pytest_asyncio.fixture
async def users(tmp_path, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "unit-test-secret-" * 3)
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'u.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    repo = UserRepository(async_sessionmaker(db, expire_on_commit=False))
    for role in Role:
        await repo.create(f"{role.value}@h.test", PASSWORD, role, role.value)
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app.state.user_repo = repo
    app.state.redis_client = RedisClient(client=fake)
    yield repo
    await fake.aclose()
    await db.dispose()


@pytest_asyncio.fixture
async def api(users):
    # ASGITransport does not run the lifespan, so no real Redis/Postgres is needed.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def _login(api, role: Role) -> dict:
    resp = await api.post(
        "/api/v1/auth/login", json={"email": f"{role.value}@h.test", "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.mark.asyncio
async def test_every_api_route_requires_authentication(api):
    checked = 0
    for path, operations in app.openapi()["paths"].items():
        url = path.replace("{patient_id}", "P1").replace("{entry_id}", "1").replace("{user_id}", "1").replace("{ward_id}", "w").replace("{adapter_name}", "flat-telemetry")
        for method in operations:
            if (method.upper(), path) in PUBLIC:
                continue
            resp = await api.request(method.upper(), url)
            assert resp.status_code == 401, f"{method.upper()} {path} -> {resp.status_code}"
            checked += 1
    assert checked >= 20


@pytest.mark.asyncio
@pytest.mark.parametrize("role,expected", [
    (Role.ADMIN, 200), (Role.DOCTOR, 200), (Role.NURSE, 403), (Role.TECHNICIAN, 403),
])
async def test_who_may_change_emergency_contacts(api, role, expected):
    resp = await api.post(
        "/api/v1/settings/contacts/number",
        json={"value": "+15550001111"}, headers=await _login(api, role),
    )
    assert resp.status_code == expected, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("role,path", [
    (Role.TECHNICIAN, "/api/v1/audit"),
    (Role.TECHNICIAN, "/api/v1/vitals/latest/P1"),
    (Role.NURSE, "/api/v1/auth/users"),
])
async def test_forbidden_reads(api, role, path):
    assert (await api.get(path, headers=await _login(api, role))).status_code == 403


@pytest.mark.asyncio
async def test_clinicians_cannot_control_simulator(api):
    resp = await api.post(
        "/api/v1/simulator/stop", json={"patient_id": "P1"},
        headers=await _login(api, Role.DOCTOR),
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_bad_password_unknown_user_and_bad_tokens(api):
    for email in ("Admin@h.test", "nobody@h.test"):
        resp = await api.post("/api/v1/auth/login", json={"email": email, "password": "x" * 12})
        assert resp.status_code == 401
    for token in ("garbage", create_access_token(1, "Admin", expires_minutes=-1)):
        resp = await api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_deactivation_and_demotion_apply_immediately(api, users):
    headers = await _login(api, Role.DOCTOR)
    doctor = await users.get_by_email("doctor@h.test")

    await users.update(doctor.id, role=Role.NURSE)
    resp = await api.post("/api/v1/settings/contacts/number", json={"value": "+1"}, headers=headers)
    assert resp.status_code == 403

    await users.update(doctor.id, is_active=False)
    assert (await api.get("/api/v1/auth/me", headers=headers)).status_code == 401


@pytest.mark.asyncio
async def test_admin_manages_users_but_cannot_lock_self_out(api, users):
    headers = await _login(api, Role.ADMIN)
    body = {"email": "new@h.test", "password": PASSWORD, "role": "Nurse", "full_name": "N"}
    created = await api.post("/api/v1/auth/users", json=body, headers=headers)
    assert created.status_code == 201
    assert "password" not in created.text
    assert (await api.post("/api/v1/auth/users", json=body, headers=headers)).status_code == 409

    admin = await users.get_by_email("admin@h.test")
    resp = await api.patch(f"/api/v1/auth/users/{admin.id}", json={"is_active": False}, headers=headers)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_device_ingest_key(api, monkeypatch):
    monkeypatch.setenv("INGEST_API_KEY", "device-key-123")
    bad = await api.post("/api/v1/vitals/ingest", json={}, headers={"X-Ingest-Key": "nope"})
    good = await api.post("/api/v1/vitals/ingest", json={}, headers={"X-Ingest-Key": "device-key-123"})
    assert bad.status_code == 401
    assert good.status_code == 422                     # authenticated, body invalid
    audit = await api.get("/api/v1/audit", headers={"X-Ingest-Key": "device-key-123"})
    assert audit.status_code == 401                    # the key grants nothing else


def test_websocket_rejects_anonymous():
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/ws/vitals/P1"):
            pass
    assert closed.value.code == 1008


@pytest.mark.asyncio
async def test_cors_only_allows_listed_origins(api):
    preflight = {"Access-Control-Request-Method": "GET"}
    ok = await api.options("/health", headers={"Origin": "http://localhost:3000", **preflight})
    bad = await api.options("/health", headers={"Origin": "https://evil.test", **preflight})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert "access-control-allow-origin" not in bad.headers


def test_cors_env_parsing(monkeypatch):
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://a.test/, *, https://b.test")
    assert cors_allowed_origins() == ["https://a.test", "https://b.test"]


def test_password_hashing():
    stored = hash_password(PASSWORD)
    assert PASSWORD not in stored
    assert verify_password(PASSWORD, stored)
    assert not verify_password("wrong", stored)
    assert not verify_password(PASSWORD, "garbage")


def test_short_jwt_secret_rejected(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "short")
    with pytest.raises(RuntimeError):
        jwt_secret()


@pytest.mark.asyncio
async def test_bootstrap_admin_only_when_empty(users, monkeypatch):
    monkeypatch.setenv("SENTINEL_ADMIN_EMAIL", "root@h.test")
    monkeypatch.setenv("SENTINEL_ADMIN_PASSWORD", PASSWORD)
    await bootstrap_admin(users)
    assert await users.get_by_email("root@h.test") is None      # users already exist
