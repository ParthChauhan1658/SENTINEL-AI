"""
The fall protocol must not block ingestion while it waits.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
import pytest_asyncio

from app.core.redis_client import RedisClient
from app.models.assessment import SHALBand
from app.models.escalation import ActionStatus, EscalationPath
from app.models.vitals import FallEvent
from app.services.fall_protocol import FallProtocol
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


def _setup(redis_client, countdown=0.4):
    ems = AsyncMock()
    ems.dispatch = AsyncMock(return_value=_ok("EMS"))
    notify = AsyncMock()
    for name, label in [("send_critical_sms", "SMS"), ("send_fcm_push", "FCM"),
                        ("send_critical_email", "EMAIL"), ("send_critical_call", "CALL")]:
        setattr(notify, name, AsyncMock(return_value=_ok(label)))
    protocol = FallProtocol(
        redis_client, ems, notify,
        monitoring_window=0.2, countdown_seconds=countdown, poll_interval=0.05,
    )
    audit = AsyncMock()
    engine = _build_engine(redis_client, notify=notify, ems=ems, fall_proto=protocol, audit_repo=audit)
    return engine, ems, audit


async def _fall(engine, pid):
    return await engine.escalate(
        _make_processed(patient_id=pid, fall_event=FallEvent.POSSIBLE_FALL),
        _make_assessment(SHALBand.NOMINAL, final_score=10.0),
        _make_reasoning(pid),
    )


@pytest.mark.asyncio
async def test_escalate_returns_while_protocol_is_still_waiting(redis_client):
    engine, ems, audit = _setup(redis_client)

    started = time.monotonic()
    result = await _fall(engine, "A")
    other = await _fall(engine, "B")              # another patient is not held up

    assert time.monotonic() - started < 0.15      # shorter than the monitoring window
    assert result.actions[0].status == ActionStatus.PENDING
    assert other.actions[0].status == ActionStatus.PENDING
    ems.dispatch.assert_not_called()

    await engine.drain()
    assert ems.dispatch.call_count == 2
    assert audit.insert.call_count == 2


@pytest.mark.asyncio
async def test_motion_arriving_during_window_cancels_fall(redis_client):
    engine, ems, _ = _setup(redis_client)
    await _fall(engine, "A")
    await redis_client.push_to_window("A", "steps_per_hour", 120.0)   # a later reading
    await engine.drain()
    ems.dispatch.assert_not_called()
    rc = await redis_client.get_client()
    assert not await rc.exists("cooldown:A:FALL")                      # false positive releases


@pytest.mark.asyncio
async def test_only_one_protocol_per_patient(redis_client):
    engine, ems, _ = _setup(redis_client)
    engine.cooldown.window_seconds = 0            # even with the cooldown disabled
    await _fall(engine, "A")
    second = await _fall(engine, "A")
    assert "already running" in second.actions[0].detail
    await engine.drain()
    ems.dispatch.assert_called_once()


@pytest.mark.asyncio
async def test_critical_ems_during_countdown_is_not_duplicated(redis_client):
    engine, ems, _ = _setup(redis_client)
    await _fall(engine, "A")
    critical = await engine.escalate(
        _make_processed(patient_id="A"), _make_assessment(SHALBand.CRITICAL), _make_reasoning("A")
    )
    assert critical.escalation_path == EscalationPath.CRITICAL   # not blocked by the fall
    await engine.drain()
    ems.dispatch.assert_called_once()


@pytest.mark.asyncio
async def test_stale_acknowledgement_does_not_silence_new_fall(redis_client):
    engine, ems, _ = _setup(redis_client)
    rc = await redis_client.get_client()
    await rc.set("fall:A:acknowledged", "1")
    await _fall(engine, "A")
    await engine.drain()
    ems.dispatch.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_audits_interrupted_protocol(redis_client):
    engine, ems, audit = _setup(redis_client, countdown=30)
    await _fall(engine, "A")
    await asyncio.sleep(0.35)                      # into the countdown
    await engine.shutdown()
    ems.dispatch.assert_not_called()
    result = audit.build_entry.call_args.kwargs["escalation_result"]
    assert result.actions[0].status == ActionStatus.FAILED
    rc = await redis_client.get_client()
    assert not await rc.exists("fall:A:state", "cooldown:A:FALL")
