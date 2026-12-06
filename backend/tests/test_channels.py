"""
Escalation channels can be switched off per ward or patient.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.redis_client import RedisClient
from app.db.config_repository import PATIENT, WARD, ConfigRepository
from app.db.database import Base
from app.models.assessment import SHALBand
from app.models.clinical_config import ConfigOverrides
from app.models.escalation import ActionStatus
from app.services.appointment_service import AppointmentService
from app.services.config_service import ConfigService
from app.services.ems_service import EMSService
from app.services.escalation_engine import EscalationEngine
from app.services.fall_protocol import FallProtocol
from app.services.notification_service import NotificationService
from tests.test_escalation_engine import _make_assessment, _make_processed, _make_reasoning

ALL_OFF = {c: False for c in ("sms", "voice", "email", "fcm", "ems", "calendly")}


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    """Real services with credentials configured; every outbound request is recorded."""
    for key, value in {
        "EMERGENCY_CONTACT_NUMBERS": "+100", "EMERGENCY_CONTACT_EMAILS": "a@h.test",
        "TWILIO_ACCOUNT_SID": "AC", "TWILIO_AUTH_TOKEN": "t", "TWILIO_FROM_NUMBER": "+1",
    }.items():
        monkeypatch.setenv(key, value)

    outbound: list[str] = []

    async def fake_post(self, url, **kwargs):
        outbound.append(str(url))
        if "ems.invalid" in str(url):
            raise httpx.ConnectError("down")
        body = {"resource": {"booking_url": "https://cal.test/x"}}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr("app.services.ems_service.EMS_RETRY_BACKOFF_SECONDS", [0, 0, 0])

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    config = ConfigService(ConfigRepository(async_sessionmaker(db, expire_on_commit=False)))
    redis = RedisClient(client=fakeredis.aioredis.FakeRedis(decode_responses=True))
    notify = NotificationService(
        twilio_account_sid="AC", twilio_auth_token="t", twilio_from_number="+1",
        resend_api_key="re", redis_client=redis, config_service=config,
    )
    ems = EMSService(api_url="https://ems.invalid/dispatch", redis_client=redis, config_service=config)
    appointment = AppointmentService(api_token="tok", event_type_uri="uri", config_service=config)
    engine = EscalationEngine(
        redis, notify, ems, appointment,
        FallProtocol(redis, ems, notify, monitoring_window=0.05, countdown_seconds=0.05, poll_interval=0.01),
        AsyncMock(),
    )
    yield SimpleNamespace(
        config=config, engine=engine, ems=ems, appointment=appointment,
        notify=notify, redis=redis, outbound=outbound,
    )
    await engine.shutdown(grace_seconds=1)
    await db.dispose()


async def _set(world, overrides, scope=PATIENT, scope_id="P001"):
    await world.config.repository.upsert(scope, scope_id, overrides, "a")
    world.config.invalidate()


def _args(band=SHALBand.CRITICAL):
    return _make_processed(), _make_assessment(band), _make_reasoning()


@pytest.mark.asyncio
@pytest.mark.parametrize("band", [SHALBand.CRITICAL, SHALBand.HIGH])
async def test_every_channel_off_sends_nothing_and_says_so(world, caplog, band):
    await _set(world, {"channels": ALL_OFF})
    result = await world.engine.escalate(*_args(band))
    assert {a.status for a in result.actions} == {ActionStatus.SKIPPED}
    assert world.outbound == []
    assert "reached NOBODY" in caplog.text


@pytest.mark.asyncio
async def test_ward_without_calendly(world):
    await world.config.repository.set_ward("P001", "icu")
    await _set(world, {"channels": {"calendly": False}}, WARD, "icu")

    result = await world.engine.escalate(*_args(SHALBand.HIGH))
    statuses = {a.action_type: a.status for a in result.actions}
    assert statuses["APPOINTMENT"] == ActionStatus.SKIPPED
    assert statuses["SMS"] == statuses["EMAIL"] == ActionStatus.SUCCESS
    assert not any("calendly" in url for url in world.outbound)

    other = await world.appointment.book_urgent_appointment(
        _make_processed(patient_id="P002"), _make_assessment(SHALBand.HIGH), _make_reasoning("P002")
    )
    assert other.status == ActionStatus.SUCCESS


@pytest.mark.asyncio
async def test_patient_setting_overrides_ward(world):
    await world.config.repository.set_ward("P001", "icu")
    await _set(world, {"channels": {"sms": False, "email": False}}, WARD, "icu")
    await _set(world, {"channels": {"sms": True}})
    assert (await world.notify.send_critical_sms(*_args())).status == ActionStatus.SUCCESS
    assert (await world.notify.send_critical_email(*_args())).status == ActionStatus.SKIPPED


@pytest.mark.asyncio
@pytest.mark.parametrize("voice,calls", [(True, 1), (False, 0)])
async def test_ems_voice_fallback_respects_voice_channel(world, voice, calls):
    await _set(world, {"channels": {"voice": voice}})
    result = await world.ems.dispatch(*_args())
    assert result.status == ActionStatus.FAILED
    assert sum("Calls" in url for url in world.outbound) == calls


@pytest.mark.asyncio
async def test_fall_protocol_respects_disabled_ems(world):
    await _set(world, {"channels": {"ems": False}})
    actions = await world.engine.fall_proto.handle(*_args())
    assert [a.status for a in actions if a.action_type == "EMS"] == [ActionStatus.SKIPPED]
    assert not any("ems.invalid" in url for url in world.outbound)


@pytest.mark.parametrize("bad", [{"pager": False}, {"sms": "no"}, {"sms": 0}])
def test_invalid_channel_settings_rejected(bad):
    with pytest.raises((ValidationError, ValueError)):
        ConfigOverrides.model_validate({"channels": bad})
