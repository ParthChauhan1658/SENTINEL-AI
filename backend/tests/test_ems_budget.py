"""
A slow EMS endpoint must not starve the other CRITICAL actions.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
import pytest_asyncio

from app.core import constants as c
from app.core.redis_client import RedisClient
from app.models.assessment import SHALBand
from app.models.escalation import ActionStatus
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


def _slow(delay, label):
    async def call(*_args):
        await asyncio.sleep(delay)
        return _ok(label)
    return AsyncMock(side_effect=call)


def _engine(redis_client, ems_delay, notify_timeout=0.2, ems_timeout=1.0, sms_delay=0.0):
    ems = AsyncMock()
    ems.dispatch = _slow(ems_delay, "EMS")
    notify = AsyncMock()
    notify.send_critical_sms = _slow(sms_delay, "SMS")
    notify.send_critical_email = AsyncMock(return_value=_ok("EMAIL"))
    notify.send_fcm_push = AsyncMock(return_value=_ok("FCM"))
    notify.send_critical_call = AsyncMock(return_value=_ok("CALL"))
    audit = AsyncMock()
    engine = _build_engine(redis_client, notify=notify, ems=ems, audit_repo=audit)
    engine.notify_timeout, engine.ems_timeout = notify_timeout, ems_timeout
    return engine, audit


async def _critical(engine):
    return await engine.escalate(
        _make_processed(), _make_assessment(SHALBand.CRITICAL), _make_reasoning()
    )


def _statuses(result):
    return {a.action_type: a.status for a in result.actions}


def test_default_budget_covers_worst_case_retries():
    worst = c.EMS_MAX_RETRIES * c.EMS_TIMEOUT_SECONDS + sum(c.EMS_RETRY_BACKOFF_SECONDS) + 10
    assert c.ESCALATION_EMS_TIMEOUT_SECONDS > worst


@pytest.mark.asyncio
async def test_slow_ems_does_not_starve_notifications_or_block(redis_client):
    engine, audit = _engine(redis_client, ems_delay=0.5)
    started = time.monotonic()
    result = await _critical(engine)

    assert time.monotonic() - started < 0.45
    statuses = _statuses(result)
    assert statuses["EMS"] == ActionStatus.PENDING
    assert all(statuses[k] == ActionStatus.SUCCESS for k in ("SMS", "EMAIL", "FCM", "CALL"))

    await engine.drain()
    follow_up = audit.build_entry.call_args.kwargs["escalation_result"]
    assert follow_up.follow_up is True
    assert _statuses(follow_up) == {"EMS": ActionStatus.SUCCESS}
    assert audit.insert.call_count == 2


@pytest.mark.asyncio
async def test_slow_notification_fails_alone(redis_client):
    engine, _ = _engine(redis_client, ems_delay=0.0, sms_delay=1.0)
    statuses = _statuses(await _critical(engine))
    assert statuses["SMS"] == ActionStatus.FAILED
    assert statuses["EMS"] == statuses["EMAIL"] == ActionStatus.SUCCESS


@pytest.mark.asyncio
async def test_ems_budget_is_enforced(redis_client):
    engine, audit = _engine(redis_client, ems_delay=5.0, ems_timeout=0.3)
    await _critical(engine)
    await engine.drain()
    outcome = audit.build_entry.call_args.kwargs["escalation_result"].actions[0]
    assert outcome.status == ActionStatus.FAILED
    assert "budget" in outcome.detail


@pytest.mark.asyncio
async def test_shutdown_audits_interrupted_ems(redis_client):
    engine, audit = _engine(redis_client, ems_delay=5.0, ems_timeout=30)
    await _critical(engine)
    await engine.shutdown(grace_seconds=0)
    outcome = audit.build_entry.call_args.kwargs["escalation_result"].actions[0]
    assert outcome.status == ActionStatus.FAILED
    assert "interrupted" in outcome.detail


@pytest.mark.asyncio
async def test_follow_up_audit_row_shares_the_incident_id(redis_client):
    engine, audit = _engine(redis_client, ems_delay=0.5)
    result = await _critical(engine)
    await engine.drain()
    results = [c.kwargs["escalation_result"] for c in audit.build_entry.call_args_list]
    assert [r.follow_up for r in results] == [False, True]
    assert results[0].escalation_id == results[1].escalation_id == result.escalation_id
    assert len({r.escalation_id for r in results}) == 1
