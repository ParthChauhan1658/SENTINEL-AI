"""
Operational metrics: recording, Prometheus rendering, the middleware and the endpoints.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.api.auth import CurrentUser, get_current_user
from app.api.routes import system as system_routes
from app.core.metrics import (
    Metrics,
    MetricsMiddleware,
    probe_db_pool,
    probe_redis,
    render_prometheus,
    route_group,
)
from app.core.redis_client import RedisClient
from app.core.security import Role, create_access_token
from app.models.escalation import ActionResult, ActionStatus, EscalationPath, EscalationResult

NOW = 1_000_000.0
RUNTIME = {
    "redis": {"up": True, "ping_seconds": 0.0004},
    "db_pool": {"available": True, "size": 10, "active": 2, "idle": 3, "overflow": 0, "max_overflow": 20},
}


def result(path=EscalationPath.CRITICAL, follow_up=False, **statuses) -> EscalationResult:
    actions = [
        ActionResult(action_type=t, status=ActionStatus(s), latency_ms=1.0, detail="")
        for t, s in statuses.items()
    ]
    return EscalationResult(
        patient_id="P1", escalation_path=path, actions=actions, total_latency_ms=1.0,
        all_succeeded=True, follow_up=follow_up, escalated_at="2026-01-01T00:00:00Z",
    )


# ── recording ─────────────────────────────────────────────────────────────────

def test_latency_quantiles_are_exact_and_windowed():
    m = Metrics(window_seconds=100)
    for i in range(1, 101):                                       # 1 ms .. 100 ms
        m.record_request("audit", i / 1000, 200, now=NOW)
    m.record_request("audit", 9.0, 200, now=NOW - 500)            # outside the window
    m.record_request("vitals", 0.002, 500, now=NOW)
    snap = m.snapshot(now=NOW)
    assert snap["latency"]["audit"] == {"count": 100, "p50": 0.05, "p95": 0.095}
    assert snap["latency"]["vitals"]["count"] == 1
    assert snap["_request_totals"][("audit", "2xx")] == 101        # totals are cumulative
    assert snap["_request_totals"][("vitals", "5xx")] == 1


def test_channel_outcomes_and_success_rate_ignore_skipped():
    m = Metrics(window_seconds=100)
    m.record_escalation(result(SMS="SUCCESS", EMAIL="FAILED", CALL="SKIPPED", EMS="PENDING"), now=NOW)
    m.record_escalation(result(SMS="SUCCESS", EMAIL="SUCCESS", FCM="SKIPPED", APPOINTMENT="SUCCESS"), now=NOW)
    ch = m.snapshot(now=NOW)["channels"]
    assert ch["sms"] == {"success": 2, "failed": 0, "skipped": 0, "pending": 0, "success_rate": 1.0}
    assert ch["email"]["success_rate"] == 0.5
    assert ch["voice"]["skipped"] == 1 and ch["voice"]["success_rate"] is None     # no attempts
    assert ch["ems"]["pending"] == 1 and ch["calendly"]["success"] == 1
    assert list(ch) == ["sms", "voice", "email", "fcm", "ems", "calendly"]


def test_old_actions_leave_the_window_but_stay_in_the_totals():
    m = Metrics(window_seconds=100)
    m.record_escalation(result(SMS="FAILED"), now=NOW - 1000)
    snap = m.snapshot(now=NOW)
    assert snap["channels"]["sms"]["failed"] == 0
    assert snap["_action_totals"][("sms", "failed")] == 1


def test_suppressed_versus_dispatched():
    m = Metrics(window_seconds=100)
    m.record_escalation(result(SMS="SUCCESS"), now=NOW)
    m.record_escalation(result(SMS="SUCCESS"), now=NOW)
    m.record_escalation(result(ESCALATION="SUPPRESSED_COOLDOWN"), now=NOW)
    m.record_escalation(result(path=EscalationPath.FALL, FALL="PENDING"), now=NOW)
    esc = m.snapshot(now=NOW)["escalations"]
    assert esc == {"dispatched": 3, "suppressed": 1, "suppression_rate": 0.25}
    assert m.snapshot(now=NOW)["_escalation_totals"][("CRITICAL", "suppressed")] == 1
    # a suppressed escalation did not use any channel
    assert m.snapshot(now=NOW)["channels"]["sms"]["success"] == 2


def test_follow_up_and_none_path_are_not_counted_as_escalations():
    m = Metrics(window_seconds=100)
    m.record_escalation(result(follow_up=True, EMS="SUCCESS"), now=NOW)
    m.record_escalation(result(path=EscalationPath.NONE), now=NOW)
    snap = m.snapshot(now=NOW)
    assert snap["escalations"] == {"dispatched": 0, "suppressed": 0, "suppression_rate": None}
    assert snap["channels"]["ems"]["success"] == 1                  # the late outcome is kept


def test_non_channel_actions_are_ignored():
    m = Metrics(window_seconds=100)
    m.record_escalation(result(FALL="PENDING", ESCALATION="SUPPRESSED_COOLDOWN"), now=NOW)
    assert all(v == 0 for c in m.snapshot(now=NOW)["channels"].values() for k, v in c.items() if k != "success_rate")


def test_reset_and_window_from_environment(monkeypatch):
    m = Metrics()
    monkeypatch.setenv("METRICS_WINDOW_SECONDS", "60")
    assert m.window_seconds == 60
    monkeypatch.setenv("METRICS_WINDOW_SECONDS", "garbage")
    assert m.window_seconds == 900
    m.record_request("x", 0.1, 200)
    m.reset()
    assert m.snapshot()["latency"] == {}


# ── Prometheus text ───────────────────────────────────────────────────────────

def parse(text: str) -> dict[str, float]:
    samples = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            samples[name] = float(value)
    return samples


def test_prometheus_output_is_well_formed():
    m = Metrics(window_seconds=100)
    m.record_request("audit", 0.01, 200, now=NOW)
    m.record_escalation(result(SMS="SUCCESS", EMAIL="FAILED"), now=NOW)
    m.record_escalation(result(ESCALATION="SUPPRESSED_COOLDOWN"), now=NOW)
    text = render_prometheus(m.snapshot(now=NOW), RUNTIME)
    assert text.endswith("\n")
    for line in text.splitlines():
        assert line.startswith("#") or re.fullmatch(r'[a-z_]+(\{[^}]*\})? (-?[0-9.e+-]+|NaN)', line), line
    s = parse(text)
    assert s['sentinel_channel_actions_total{channel="sms",outcome="success"}'] == 1
    assert s['sentinel_channel_actions_window{channel="email",outcome="failed"}'] == 1
    assert s['sentinel_channel_success_ratio_window{channel="email"}'] == 0.0
    assert s['sentinel_escalations_window{outcome="dispatched"}'] == 1
    assert s['sentinel_escalations_window{outcome="suppressed"}'] == 1
    assert s["sentinel_alert_suppression_ratio_window"] == 0.5
    assert s['sentinel_escalations_total{path="CRITICAL",outcome="suppressed"}'] == 1
    assert s['sentinel_http_request_duration_seconds_window{route_group="audit",quantile="0.95"}'] == 0.01
    assert s['sentinel_db_pool_connections{state="active"}'] == 2
    assert s['sentinel_db_pool_connections{state="idle"}'] == 3
    assert s["sentinel_db_pool_size"] == 10 and s["sentinel_redis_up"] == 1
    assert s["sentinel_redis_ping_seconds"] == 0.0004
    # every channel x outcome series exists even when it is zero, so alerts never see a gap
    assert len([k for k in s if k.startswith("sentinel_channel_actions_window")]) == 6 * 4
    help_types = re.findall(r"^# TYPE (\S+) (counter|gauge)$", text, re.M)
    assert len({name for name, _ in help_types}) == len(help_types)


def test_prometheus_without_data_and_with_redis_down():
    down = {"redis": {"up": False, "ping_seconds": None}, "db_pool": {"available": False}}
    text = render_prometheus(Metrics(window_seconds=100).snapshot(now=NOW), down)
    s = parse(text)
    assert s["sentinel_redis_up"] == 0
    assert text.count("sentinel_redis_ping_seconds NaN") == 1
    assert s["sentinel_alert_suppression_ratio_window"] != s["sentinel_alert_suppression_ratio_window"]   # NaN
    assert "sentinel_db_pool_connections{" not in text


# ── probes ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_redis_probe_up_and_down():
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    up = await probe_redis(RedisClient(client=fake))
    assert up["up"] is True and up["ping_seconds"] >= 0

    class Broken:
        async def get_client(self):
            raise ConnectionError("down")

    assert await probe_redis(Broken()) == {"up": False, "ping_seconds": None}
    await fake.aclose()


def test_db_pool_probe_reads_queue_pool_counters_and_tolerates_other_pools():
    pool = SimpleNamespace(size=lambda: 10, checkedout=lambda: 4, checkedin=lambda: 6,
                           overflow=lambda: -6, _max_overflow=20)
    got = probe_db_pool(SimpleNamespace(pool=pool))
    assert got == {"available": True, "size": 10, "active": 4, "idle": 6, "overflow": 0, "max_overflow": 20}
    pool.overflow = lambda: 3
    assert probe_db_pool(SimpleNamespace(pool=pool))["overflow"] == 3
    assert probe_db_pool(SimpleNamespace(pool=object())) == {"available": False}


# ── middleware and endpoints ──────────────────────────────────────────────────

ROLE_IDS = {role: i for i, role in enumerate(Role, start=1)}


class StubUsers:
    async def get(self, user_id: int):
        role = next(r for r, i in ROLE_IDS.items() if i == user_id)
        return SimpleNamespace(id=user_id, email=f"{role.value}@h.test", full_name=role.value,
                               role=role.value, is_active=True)


@pytest_asyncio.fixture
async def app_and_client(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "unit-test-secret-" * 3)
    registry = Metrics(window_seconds=600)
    monkeypatch.setattr(system_routes, "metrics", registry)
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app = FastAPI()
    app.add_middleware(MetricsMiddleware, registry=registry)
    app.include_router(system_routes.router)
    app.state.redis_client = RedisClient(client=fake)
    app.state.user_repo = StubUsers()

    @app.get("/api/v1/audit/{entry_id}")
    async def audit_one(entry_id: int):
        return {"id": entry_id}

    @app.get("/api/v1/vitals/boom")
    async def boom():
        raise RuntimeError("boom")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as client:
        client.registry = registry
        yield client
    await fake.aclose()


def bearer(role: Role) -> dict:
    return {"Authorization": f"Bearer {create_access_token(ROLE_IDS[role], role.value)}"}


@pytest.mark.asyncio
async def test_middleware_groups_by_route_template_not_url(app_and_client):
    client = app_and_client
    for i in (1, 2, 3):
        await client.get(f"/api/v1/audit/{i}")
    await client.get("/api/v1/audit/not-a-number")                  # 422 from the same route
    await client.get("/no/such/route")
    await client.get("/api/v1/vitals/boom")                          # unhandled error -> 500
    snap = client.registry.snapshot()
    assert snap["_request_totals"][("audit", "2xx")] == 3
    assert snap["_request_totals"][("audit", "4xx")] == 1
    assert snap["_request_totals"][("unmatched", "4xx")] == 1
    assert snap["_request_totals"][("vitals", "5xx")] == 1
    assert set(snap["latency"]) == {"audit", "unmatched", "vitals"}      # no per-id series


@pytest.mark.asyncio
async def test_metrics_endpoint_is_not_counted_and_serves_prometheus_text(app_and_client):
    client = app_and_client
    resp = await client.get("/metrics", headers=bearer(Role.TECHNICIAN))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert "sentinel_redis_up 1" in resp.text
    assert "metrics" not in {g for g, _ in client.registry.snapshot()["_request_totals"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("role,expected", [
    (Role.ADMIN, 200), (Role.TECHNICIAN, 200), (Role.DOCTOR, 403), (Role.NURSE, 403),
])
async def test_metrics_permissions(app_and_client, role, expected):
    assert (await app_and_client.get("/metrics", headers=bearer(role))).status_code == expected
    assert (await app_and_client.get("/metrics")).status_code == 401


@pytest.mark.asyncio
async def test_summary_is_open_to_every_role_and_has_no_patient_data(app_and_client):
    client = app_and_client
    await client.get("/api/v1/audit/1")
    client.registry.record_escalation(result(SMS="SUCCESS"))
    for role in Role:
        resp = await client.get("/api/v1/system/summary", headers=bearer(role))
        assert resp.status_code == 200, role
    assert (await client.get("/api/v1/system/summary")).status_code == 401
    body = resp.json()
    assert body["channels"]["sms"]["success"] == 1
    assert body["escalations"]["dispatched"] == 1
    assert body["redis"]["up"] is True and body["redis"]["ping_ms"] >= 0
    assert body["latency"]["audit"]["count"] == 1 and "p95_ms" in body["latency"]["audit"]
    assert "P1" not in resp.text


def test_route_group_naming():
    from fastapi.routing import APIRoute

    def group(path):
        return route_group({"route": APIRoute(path, lambda: None)})

    assert group("/api/v1/audit/{entry_id}/feedback") == "audit"
    assert group("/api/v1/fall/{patient_id}/acknowledge") == "fall"
    assert group("/health") == "health"
    assert group("/metrics") == "metrics"
    assert route_group({}) == "unmatched"


# ── token for scrapers (real app) ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_scraper_token_on_the_real_app(monkeypatch):
    from app.main import app as real_app

    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    real_app.state.redis_client = RedisClient(client=fake)
    token = "scraper-token-0123456789"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=real_app), base_url="http://t") as client:
        assert (await client.get("/metrics")).status_code == 401                  # nothing configured
        monkeypatch.setenv("METRICS_TOKEN", token)
        assert (await client.get("/metrics", headers={"Authorization": f"Bearer {token}"})).status_code == 200
        assert (await client.get("/metrics", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await client.get("/api/v1/system/summary", headers={"Authorization": f"Bearer {token}"})).status_code == 401
        monkeypatch.setenv("METRICS_TOKEN", "short")                              # too short: ignored
        assert (await client.get("/metrics", headers={"Authorization": "Bearer short"})).status_code == 401
    await fake.aclose()
