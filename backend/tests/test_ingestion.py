"""
Ingestion adapters.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pandas as pd
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import require_ingest
from app.api.routes import vitals as vitals_routes
from app.core.redis_client import RedisClient
from app.ingestion import (
    HTTP_ADAPTERS,
    AdapterError,
    CsvRowAdapter,
    FlatTelemetryAdapter,
    RestJsonAdapter,
    VitalsSourceAdapter,
    WebSocketJsonAdapter,
)
from app.models.vitals import ECGRhythm, FallEvent, VitalReading
from app.services.signal_processor import SignalProcessor
from app.services.simulator import DataSimulator

DATASET = Path(__file__).resolve().parents[2] / "data" / "dataset.csv"

TELEMETRY = {
    "dev": "WB-93", "seq": 4711, "subject": "P01", "ts_ms": 1767225600000,
    "pulse": "112", "breaths": 22, "ox_sat": 0.93, "temp_f": 101.1, "rmssd_s": 0.031,
    "steps_5m": 3, "motion": "still", "rhythm": "AFIB", "evt": "fall_suspected",
    "link_q": 0.92, "gps": "19.0760,72.8777", "battery": "71%",
}

CANONICAL = {
    "reading_id": "r1", "patient_id": "P01", "session_id": "s1",
    "timestamp": "2026-01-01T00:00:00Z", "heart_rate": 80,
}


@pytest.mark.parametrize("adapter", [
    CsvRowAdapter(), RestJsonAdapter(), WebSocketJsonAdapter(), FlatTelemetryAdapter(),
])
def test_all_paths_share_the_interface(adapter):
    assert isinstance(adapter, VitalsSourceAdapter)
    with pytest.raises(AdapterError):
        adapter.normalize({})
    with pytest.raises(AdapterError):
        adapter.normalize(["not", "an", "object"])


@pytest.mark.parametrize("adapter", [RestJsonAdapter(), WebSocketJsonAdapter()])
def test_canonical_adapters(adapter):
    assert adapter.normalize(CANONICAL) == VitalReading.model_validate(CANONICAL)


def test_csv_adapter_maps_dataset_columns():
    row = pd.read_csv(DATASET).iloc[0]
    reading = CsvRowAdapter().normalize(row)
    assert reading.patient_id == row["patient_id"]
    assert reading.heart_rate == float(row["heart_rate_bpm"])
    assert reading.hrv_ms == float(row["hrv_rmssd_ms"])
    assert CsvRowAdapter(patient_id="X").normalize(row).patient_id == "X"


def test_simulator_loads_every_row_through_the_adapter():
    assert len(DataSimulator(None)._load_csv(str(DATASET), "P01")) == 1000


def test_flat_telemetry_converts_names_and_units():
    r = FlatTelemetryAdapter().normalize(TELEMETRY)
    assert (r.reading_id, r.patient_id) == ("WB-93-4711", "P01")
    assert (r.heart_rate, r.respiratory_rate, r.spo2) == (112, 22, 93)
    assert r.body_temperature == 38.4                        # 101.1 °F
    assert r.hrv_ms == 31                                    # 0.031 s
    assert r.steps_per_hour == 36
    assert r.signal_quality == pytest.approx(92)
    assert r.ecg_rhythm == ECGRhythm.AFIB
    assert r.fall_event == FallEvent.POSSIBLE_FALL
    assert (r.latitude, r.location_stale) == (19.076, False)
    assert r.timestamp == datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("junk", ["--", "", "ERR", None, "nan", "inf", True])
def test_unreadable_values_become_missing_not_zero(junk):
    r = FlatTelemetryAdapter().normalize({**TELEMETRY, "pulse": junk, "gps": "bad"})
    assert r.heart_rate is None
    assert r.latitude is None and r.location_stale
    assert not any(isinstance(v, float) and not math.isfinite(v) for v in r.model_dump().values())


@pytest.mark.parametrize("change", [
    {"ox_sat": 93},                  # percent where a fraction is required
    {"link_q": 92},
    {"evt": "FALL_DETECTED_V2"},     # never silently treated as "no fall"
    {"ts_ms": 1767225600},           # seconds, not milliseconds
    {"ts_ms": None},
    {"subject": ""},
])
def test_untrustworthy_payloads_are_rejected(change):
    with pytest.raises(AdapterError):
        FlatTelemetryAdapter().normalize({**TELEMETRY, **change})


def test_renamed_vendor_keys_fail_loudly():
    with pytest.raises(AdapterError):
        FlatTelemetryAdapter().normalize(
            {"dev": "d", "seq": 1, "subject": "P", "ts_ms": 1767225600000, "heartRate": 80}
        )


@pytest.mark.asyncio
async def test_adapted_reading_flows_through_signal_processor():
    redis = RedisClient(client=fakeredis.aioredis.FakeRedis(decode_responses=True))
    processed = await SignalProcessor(redis).process(
        FlatTelemetryAdapter().normalize({**TELEMETRY, "ox_sat": 0.83, "evt": ""})
    )
    assert processed.hard_override.override_type == "SPO2_CRITICAL"


@pytest.fixture
def app():
    app = FastAPI()
    app.include_router(vitals_routes.router)
    app.dependency_overrides[require_ingest] = lambda: None
    app.state.pipeline = AsyncMock()
    return app


@pytest_asyncio.fixture
async def api(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


@pytest.mark.asyncio
async def test_http_ingestion_routes(app, api):
    assert (await api.post("/api/v1/vitals/ingest", json=CANONICAL)).status_code == 200
    assert (await api.post("/api/v1/vitals/ingest/flat-telemetry", json=TELEMETRY)).status_code == 200
    assert (await api.post("/api/v1/vitals/ingest/unknown", json={})).status_code == 404
    bad = await api.post("/api/v1/vitals/ingest/flat-telemetry", json={**TELEMETRY, "ox_sat": 93})
    assert bad.status_code == 422 and "ox_sat" in bad.json()["detail"]
    assert app.state.pipeline.process.await_count == 2
    assert "flat-telemetry" in HTTP_ADAPTERS


def test_websocket_ingestion_uses_adapter(app, monkeypatch):
    async def allow(_ws):
        return True

    monkeypatch.setattr(vitals_routes, "websocket_may_ingest", allow)
    app.state.redis_client = AsyncMock()
    with TestClient(app).websocket_connect("/ws/vitals/P01") as ws:
        ws.send_json({"nope": 1})
        assert ws.receive_json()["error"] == "invalid_reading"
        ws.send_json(CANONICAL)
        ws.send_json({"nope": 1})
        ws.receive_json()
    app.state.pipeline.process.assert_awaited_once()
