"""
Per-hospital / ward / patient scoring configuration.
"""

from __future__ import annotations

from datetime import datetime, timezone

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.auth import CurrentUser, get_current_user
from app.api.routes import config as config_routes
from app.core.redis_client import RedisClient
from app.core.security import Role
from app.db.config_repository import HOSPITAL, HOSPITAL_SCOPE_ID, PATIENT, WARD, ConfigRepository
from app.db.database import Base
from app.ml.isolation_forest import IsolationForestWrapper
from app.models.assessment import SHALBand
from app.models.clinical_config import DEFAULT_CONFIG, ClinicalConfig, ConfigOverrides
from app.models.vitals import ProcessedReading, VitalReading
from app.services.config_service import ConfigService
from app.services.scoring_engine import ScoringEngine, _classify_band


def _original_score(vital: str, v: float) -> int:
    """The pre-refactor integer-range table, kept as an oracle for whole-number input."""
    if vital == "heart_rate":
        if v <= 40 or v >= 131: return 3
        if 111 <= v <= 130: return 2
        if 41 <= v <= 50 or 91 <= v <= 110: return 1
    elif vital == "respiratory_rate":
        if v <= 8: return 3
        if v >= 25: return 2
        if 9 <= v <= 11 or 21 <= v <= 24: return 1
    elif vital == "spo2":
        if v <= 91: return 3
        if 92 <= v <= 93: return 2
        if 94 <= v <= 95: return 1
    elif vital == "body_temperature":
        if v <= 35.0: return 3
        if v >= 39.1: return 2
        if 35.1 <= v <= 36.0 or 38.1 <= v <= 39.0: return 1
    elif vital == "hrv_ms":
        if v < 25: return 3
        if 25 <= v <= 39: return 2
        if 40 <= v <= 54: return 1
    return 0


@pytest.mark.parametrize("vital,start,stop,step", [
    ("heart_rate", 20, 251, 1), ("respiratory_rate", 4, 61, 1), ("spo2", 50, 101, 1),
    ("hrv_ms", 5, 201, 1), ("body_temperature", 320, 431, 1),     # tenths of a degree
])
def test_whole_number_readings_score_exactly_as_before(vital, start, stop, step):
    scale = 10 if vital == "body_temperature" else 1
    for raw in range(start, stop, step):
        value = raw / scale
        assert DEFAULT_CONFIG.score_vital(vital, value) == _original_score(vital, value), (vital, value)


# Fractional readings used to fall between ranges and score 0; they now follow the band
# of the integer range they sit above.
@pytest.mark.parametrize("vital,value,expected", [
    ("spo2", 91.5, 2), ("spo2", 93.5, 1), ("spo2", 95.5, 0), ("spo2", 91.0, 3), ("spo2", 92.0, 2),
    ("heart_rate", 40.5, 1), ("heart_rate", 50.5, 0), ("heart_rate", 90.5, 1),
    ("heart_rate", 110.5, 2), ("heart_rate", 130.5, 3),
    ("respiratory_rate", 8.5, 1), ("respiratory_rate", 11.5, 1), ("respiratory_rate", 20.5, 1),
    ("respiratory_rate", 24.5, 1), ("respiratory_rate", 12.0, 0), ("respiratory_rate", 20.0, 0),
    ("body_temperature", 35.05, 1), ("body_temperature", 36.05, 0), ("body_temperature", 38.05, 1),
    ("body_temperature", 39.05, 2),
    ("hrv_ms", 24.9, 3), ("hrv_ms", 39.5, 2), ("hrv_ms", 54.5, 1), ("hrv_ms", 55.0, 0),
])
def test_fractional_readings_no_longer_fall_between_bands(vital, value, expected):
    assert DEFAULT_CONFIG.score_vital(vital, value) == expected


@pytest.mark.parametrize("vital", ["heart_rate", "respiratory_rate", "spo2", "body_temperature", "hrv_ms"])
def test_no_zero_score_sits_between_two_scored_values(vital):
    """The old bug's signature: a 0 with an abnormal score just below and just above it."""
    for i in range(200, 26000):
        v = i / 100
        if DEFAULT_CONFIG.score_vital(vital, v) == 0:
            below = DEFAULT_CONFIG.score_vital(vital, v - 0.3)
            above = DEFAULT_CONFIG.score_vital(vital, v + 0.3)
            assert not (below > 0 and above > 0), (vital, v)


@pytest.mark.parametrize("score,band", [
    (29, "NOMINAL"), (29.1, "ELEVATED"), (49, "ELEVATED"), (50, "WARNING"),
    (69, "WARNING"), (70, "HIGH"), (79, "HIGH"), (79.1, "CRITICAL"),
])
def test_default_band_cutoffs(score, band):
    assert _classify_band(score).value == band


@pytest.mark.parametrize("bad", [
    {"band_cutoffs": {"nominal_max": 50, "elevated_max": 40, "warning_max": 69, "high_max": 79}},
    {"band_cutoffs": {"high_max": 60}},                                  # partial set
    {"band_cutoffs": {"nominal_max": 29, "elevated_max": 49, "warning_max": 69, "high_max": 100}},
    {"sl1_thresholds": {"blood_pressure": []}},
    {"sl1_thresholds": {"spo2": [{"points": 9, "ranges": [{"lte": 90}]}]}},
    {"sl1_thresholds": {"spo2": [{"points": 1, "ranges": [{}]}]}},
    {"sl1_thresholds": {"spo2": [{"points": 1, "ranges": [{"gte": 95, "lte": 90}]}]}},
    {"sl3_criteria": {"sirz": {"hr_gt": 1}}},
    {"sl3_criteria": {"sirs": {"hr_above": 1}}},
    {"band_cutof": {}},
])
def test_invalid_overrides_rejected(bad):
    with pytest.raises((ValidationError, ValueError)):
        ConfigOverrides.model_validate(bad)


@pytest_asyncio.fixture
async def service(tmp_path):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield ConfigService(ConfigRepository(async_sessionmaker(db, expire_on_commit=False)))
    await db.dispose()


# A COPD ward that tolerates lower SpO2.
COPD_SPO2 = {"sl1_thresholds": {"spo2": [
    {"points": 3, "ranges": [{"lt": 84}]},
    {"points": 1, "ranges": [{"gte": 84, "lt": 88}]},
]}}


@pytest.mark.asyncio
async def test_layers_apply_in_order(service):
    repo = service.repository
    await repo.upsert(HOSPITAL, HOSPITAL_SCOPE_ID, {"sl3_criteria": {"sirs": {"hr_gt": 95}}}, "a")
    await repo.set_ward("P1", "copd")
    await repo.upsert(WARD, "copd", {**COPD_SPO2, "sl3_criteria": {"sirs": {"rr_gt": 24}}}, "a")
    await repo.upsert(PATIENT, "P1", {"sl3_criteria": {"sirs": {"hr_gt": 105}}}, "a")

    resolved = await service.resolve("P1")
    sirs = resolved.config.sl3_criteria.sirs
    assert (sirs.hr_gt, sirs.rr_gt, sirs.temp_gt) == (105, 24, 38.0)
    assert resolved.config.score_vital("spo2", 90) == 0
    assert resolved.config.score_vital("heart_rate", 120) == 2       # untouched vital
    assert resolved.label == "hospital@1,ward:copd@1,patient@1"

    other = await service.resolve("P2")                              # not on the ward
    assert other.config.sl3_criteria.sirs.hr_gt == 95
    assert other.config.score_vital("spo2", 90) == 3


@pytest.mark.asyncio
async def test_database_outage_keeps_last_known_then_defaults(service, monkeypatch):
    await service.repository.upsert(PATIENT, "P1", COPD_SPO2, "a")
    await service.resolve("P1")

    async def down(*_):
        raise ConnectionError("db down")

    monkeypatch.setattr(service.repository, "get_ward", down)
    service.invalidate()
    known, unknown = await service.resolve("P1"), await service.resolve("NEW")
    assert known.degraded and known.config.score_vital("spo2", 90) == 0
    assert unknown.degraded and unknown.config == ClinicalConfig()


def _reading(patient_id: str, **vitals) -> ProcessedReading:
    base = dict(heart_rate=112.0, respiratory_rate=22.0, spo2=90.0, body_temperature=38.4, hrv_ms=45.0)
    base.update(vitals)
    original = VitalReading(
        reading_id="r", patient_id=patient_id, session_id="s",
        timestamp=datetime.now(timezone.utc), **base,
    )
    return ProcessedReading(
        original=original, validated_vitals=base, is_interpolated={},
        threshold_flags={}, window_trends={}, processed_at=original.timestamp,
    )


@pytest.mark.asyncio
async def test_scoring_engine_uses_patient_config_at_runtime(service):
    redis = RedisClient(client=fakeredis.aioredis.FakeRedis(decode_responses=True))
    engine = ScoringEngine(redis, IsolationForestWrapper(model_path="missing.pkl"), service)

    before = await engine.score(_reading("P1"))
    assert before.config_applied == "defaults"
    assert before.sl1.vital_scores["spo2"] == 3

    await service.repository.upsert(PATIENT, "P1", {
        **COPD_SPO2,
        "sl3_criteria": {"sirs": {"temp_gt": 39.0}},
        "band_cutoffs": {"nominal_max": 10, "elevated_max": 20, "warning_max": 30, "high_max": 99},
    }, "a")
    service.invalidate()
    after = await engine.score(_reading("P1"))

    assert after.sl1.vital_scores["spo2"] == 0
    assert "SIRS / Early Sepsis" in before.sl3.syndromes_fired
    assert "SIRS / Early Sepsis" not in after.sl3.syndromes_fired
    assert after.shal_band == (SHALBand.CRITICAL if after.final_score > 99 else SHALBand.HIGH)
    assert after.config_applied == "patient@1"


@pytest_asyncio.fixture
async def api(service):
    app = FastAPI()
    app.include_router(config_routes.router)
    app.state.config_service = service
    user = {"role": Role.ADMIN}
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(1, "admin@h.test", "A", user["role"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        client.user = user
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/api/v1/config/hospital", "/api/v1/config/wards/icu", "/api/v1/config/patients/P1"])
async def test_crud(api, url):
    assert (await api.get(url)).status_code == 404
    created = await api.put(url, json=COPD_SPO2)
    assert created.status_code == 200, created.text
    assert created.json()["updated_by"] == "admin@h.test"
    assert (await api.put(url, json={})).json()["revision"] == 2
    assert (await api.get(url)).json()["overrides"] == {}
    assert len((await api.get("/api/v1/config")).json()["configs"]) == 1
    assert (await api.delete(url)).status_code == 200
    assert (await api.delete(url)).status_code == 404


@pytest.mark.asyncio
async def test_ward_assignment_and_effective_config(api):
    await api.put("/api/v1/config/wards/copd", json=COPD_SPO2)
    assert (await api.put("/api/v1/config/patients/P1/ward", json={"ward_id": "copd"})).status_code == 200
    effective = (await api.get("/api/v1/config/patients/P1/effective")).json()
    assert effective["ward_id"] == "copd" and effective["layers"] == ["ward:copd@1"]
    assert effective["config"]["sl1_thresholds"]["spo2"][0]["ranges"] == [{"lt": 84.0}]
    assert (await api.delete("/api/v1/config/patients/P1/ward")).status_code == 200
    assert (await api.get("/api/v1/config/patients/P1/effective")).json()["layers"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.DOCTOR, Role.NURSE, Role.TECHNICIAN])
async def test_only_admin_may_manage_config(api, role):
    api.user["role"] = role
    assert (await api.get("/api/v1/config")).status_code == 403
    assert (await api.put("/api/v1/config/hospital", json={})).status_code == 403


@pytest.mark.asyncio
async def test_api_rejects_invalid_config(api):
    resp = await api.put("/api/v1/config/hospital", json={"sl3_criteria": {"nope": {"x": 1}}})
    assert resp.status_code == 422


ALL_ALERTS_OFF = {"sms": False, "voice": False, "email": False, "fcm": False, "ems": False}


@pytest.mark.asyncio
async def test_zero_alerting_config_needs_explicit_confirmation(api):
    url = "/api/v1/config/patients/P1"
    rejected = await api.put(url, json={"channels": ALL_ALERTS_OFF})
    assert rejected.status_code == 422
    assert "all_channels_disabled_confirmed" in rejected.json()["detail"]
    assert "patient 'P1'" in rejected.json()["detail"]
    assert (await api.get(url)).status_code == 404                     # nothing was stored

    still = await api.put(url, json={"channels": ALL_ALERTS_OFF, "all_channels_disabled_confirmed": False})
    assert still.status_code == 422

    ok = await api.put(url, json={"channels": ALL_ALERTS_OFF, "all_channels_disabled_confirmed": True})
    assert ok.status_code == 200 and ok.json()["overrides"]["all_channels_disabled_confirmed"] is True


@pytest.mark.asyncio
async def test_calendly_off_alone_is_not_zero_alerting(api):
    resp = await api.put("/api/v1/config/hospital", json={"channels": {"calendly": False}})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_hospital_and_ward_writes_are_checked_too(api):
    assert (await api.put("/api/v1/config/hospital", json={"channels": ALL_ALERTS_OFF})).status_code == 422
    assert (await api.put("/api/v1/config/wards/icu", json={"channels": ALL_ALERTS_OFF})).status_code == 422
    # a ward that is off only after layering on a hospital that already disabled the rest
    await api.put("/api/v1/config/hospital", json={"channels": {"sms": False, "voice": False, "email": False}})
    assert (await api.put("/api/v1/config/wards/icu", json={"channels": {"fcm": False, "ems": False}})).status_code == 422
    assert (await api.put("/api/v1/config/wards/icu", json={"channels": {"fcm": False}})).status_code == 200
    # a later patient override that completes the set is also caught
    await api.put("/api/v1/config/patients/P9/ward", json={"ward_id": "icu"})
    assert (await api.put("/api/v1/config/patients/P9", json={"channels": {"ems": False}})).status_code == 422


@pytest.mark.asyncio
async def test_hospital_change_does_not_reject_on_unrelated_legacy_docs(api):
    await api.put("/api/v1/config/patients/P1", json={"channels": ALL_ALERTS_OFF, "all_channels_disabled_confirmed": True})
    assert (await api.put("/api/v1/config/hospital", json={"channels": {"calendly": False}})).status_code == 200
