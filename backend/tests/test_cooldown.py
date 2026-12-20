"""
Alert cooldown / de-duplication.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.redis_client import RedisClient
from app.db.audit_repository import AuditRepository
from app.db.database import Base, add_missing_columns
from app.models.assessment import SHALBand
from app.models.escalation import ActionResult, ActionStatus, EscalationPath
from app.models.vitals import FallEvent
from app.services.cooldown import AlertCooldown, configured_window_seconds
from tests.test_escalation_engine import (
    _build_engine,
    _make_assessment,
    _make_processed,
    _make_reasoning,
    _ok,
)


@pytest_asyncio.fixture
async def redis_client():
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield RedisClient(client=fake)
    await fake.aclose()


async def _run(engine, band=SHALBand.CRITICAL, override=None, fall=FallEvent.NONE, pid="P001"):
    assessment = _make_assessment(
        band, hard_override_active=override is not None, hard_override_type=override
    )
    return await engine.escalate(
        _make_processed(patient_id=pid, fall_event=fall), assessment, _make_reasoning(pid)
    )


def _suppressed(result) -> bool:
    return [a.status for a in result.actions] == [ActionStatus.SUPPRESSED_COOLDOWN]


@pytest.mark.asyncio
async def test_repeat_critical_is_suppressed_and_audited(redis_client):
    ems = AsyncMock()
    ems.dispatch = AsyncMock(return_value=_ok("EMS"))
    audit = AsyncMock()
    engine = _build_engine(redis_client, ems=ems, audit_repo=audit)

    first, second = await _run(engine), await _run(engine)

    assert not _suppressed(first)
    assert _suppressed(second)
    ems.dispatch.assert_called_once()
    assert audit.insert.call_count == 2          # suppression is recorded, not dropped


@pytest.mark.asyncio
async def test_high_to_critical_fires_but_not_the_reverse(redis_client):
    engine = _build_engine(redis_client)
    assert not _suppressed(await _run(engine, SHALBand.HIGH))
    assert _suppressed(await _run(engine, SHALBand.HIGH))
    assert not _suppressed(await _run(engine, SHALBand.CRITICAL))
    assert _suppressed(await _run(engine, SHALBand.HIGH))


@pytest.mark.asyncio
async def test_new_hard_override_breaks_through(redis_client):
    engine = _build_engine(redis_client)
    assert not _suppressed(await _run(engine, override="SPO2_CRITICAL"))
    assert _suppressed(await _run(engine, override="SPO2_CRITICAL"))
    assert _suppressed(await _run(engine))                    # score-only CRITICAL
    assert not _suppressed(await _run(engine, override="ECG_LETHAL_RHYTHM"))


@pytest.mark.asyncio
async def test_cooldown_is_per_patient(redis_client):
    engine = _build_engine(redis_client)
    await _run(engine, pid="A")
    assert not _suppressed(await _run(engine, pid="B"))


@pytest.mark.asyncio
async def test_fires_again_after_window_expires(redis_client):
    engine = _build_engine(redis_client)
    await _run(engine)
    rc = await redis_client.get_client()
    assert 0 < await rc.ttl("cooldown:P001:CRITICAL") <= 300
    await rc.delete("cooldown:P001:CRITICAL")                  # simulate expiry
    assert not _suppressed(await _run(engine))


@pytest.mark.asyncio
async def test_zero_window_disables(redis_client):
    engine = _build_engine(redis_client)
    engine.cooldown = AlertCooldown(redis_client, window_seconds=0)
    await _run(engine)
    assert not _suppressed(await _run(engine))


def test_window_from_env(monkeypatch):
    monkeypatch.setenv("ALERT_COOLDOWN_SECONDS", "42")
    assert configured_window_seconds() == 42
    monkeypatch.setenv("ALERT_COOLDOWN_SECONDS", "abc")
    assert configured_window_seconds() == 300


@pytest.mark.asyncio
async def test_total_failure_releases_cooldown(redis_client):
    failed = lambda t: ActionResult(action_type=t, status=ActionStatus.FAILED, latency_ms=1)
    appointment = AsyncMock()
    appointment.book_urgent_appointment = AsyncMock(return_value=failed("APPOINTMENT"))
    notify = AsyncMock()
    notify.send_critical_sms = AsyncMock(return_value=failed("SMS"))
    notify.send_critical_email = AsyncMock(return_value=failed("EMAIL"))
    engine = _build_engine(redis_client, notify=notify, appointment=appointment)

    await _run(engine, SHALBand.HIGH)
    assert not _suppressed(await _run(engine, SHALBand.HIGH))


@pytest.mark.asyncio
async def test_high_cooldown_does_not_swallow_a_fall(redis_client):
    engine = _build_engine(redis_client)
    await _run(engine, SHALBand.HIGH)
    result = await _run(engine, SHALBand.HIGH, fall=FallEvent.CONFIRMED_FALL)
    await engine.drain()
    assert result.escalation_path == EscalationPath.FALL
    assert not _suppressed(result)


@pytest.mark.asyncio
async def test_critical_dispatch_covers_its_own_fall(redis_client):
    engine = _build_engine(redis_client)
    await _run(engine, fall=FallEvent.CONFIRMED_FALL)
    assert _suppressed(await _run(engine, fall=FallEvent.CONFIRMED_FALL))
    engine.fall_proto.handle.assert_not_called()


@pytest.mark.asyncio
async def test_suppressed_status_persisted_in_audit_table(redis_client, tmp_path):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    repo = AuditRepository(async_sessionmaker(db, expire_on_commit=False))
    engine = _build_engine(redis_client, audit_repo=repo)

    await _run(engine)
    await _run(engine)

    statuses = sorted(e.escalation_status for e in await repo.get_recent())
    assert statuses == ["DISPATCHED", "SUPPRESSED_COOLDOWN"]
    await db.dispose()


def test_existing_audit_table_gains_new_column():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE audit_log (id INTEGER PRIMARY KEY)"))
        add_missing_columns(conn)
        add_missing_columns(conn)               # idempotent
        assert "escalation_status" in {c["name"] for c in inspect(conn).get_columns("audit_log")}


@pytest.mark.asyncio
async def test_engine_feeds_the_metrics_registry(redis_client):
    """The real escalation engine records dispatches, suppressions and channel outcomes."""
    from app.core.metrics import metrics

    metrics.reset()
    engine = _build_engine(redis_client, ems=AsyncMock(dispatch=AsyncMock(return_value=_ok("EMS"))))
    await _run(engine)
    await _run(engine)                                     # suppressed by the cooldown
    snap = metrics.snapshot()
    assert snap["escalations"]["dispatched"] == 1
    assert snap["escalations"]["suppressed"] == 1
    assert snap["escalations"]["suppression_rate"] == 0.5
    assert snap["channels"]["ems"]["success"] == 1          # only the first one used a channel
    metrics.reset()
