"""
Clinician feedback, feedback statistics and the Admin audit export.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.auth import CurrentUser, get_current_user
from app.api.routes import audit as audit_routes
from app.api.routes.audit import _parse_when
from app.core.security import PERMISSIONS, Permission, Role
from app.db.audit_repository import AuditRepository
from app.db.config_repository import ConfigRepository
from app.db.database import Base, add_missing_columns
from app.db.models import AuditLogEntry
from app.services.feedback_stats import NO_SYNDROME, UNASSIGNED_WARD, summarize_feedback


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def make_entry(patient="P1", when=None, status="DISPATCHED", syndromes=None, escalation_id=None, **extra):
    return AuditLogEntry(
        patient_id=patient, session_id="s", reading_id=f"r-{patient}-{when}",
        escalated_at=when or utc(2026, 1, 10, 12), final_score=90.0, shal_band="CRITICAL",
        hard_override_active=False, decision_source="RULE_BASED", reasoning_summary="summary",
        confidence=0.9, vitals_snapshot=json.dumps({"heart_rate": 150}),
        syndromes_fired=json.dumps(syndromes if syndromes is not None else []),
        trends_fired="[]", escalation_status=status, escalation_id=escalation_id, **extra,
    )


@pytest_asyncio.fixture
async def stack(tmp_path):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(db, expire_on_commit=False)
    yield SimpleNamespace(audit=AuditRepository(factory), config=ConfigRepository(factory))
    await db.dispose()


@pytest_asyncio.fixture
async def api(stack):
    app = FastAPI()
    app.include_router(audit_routes.router)
    app.state.audit_repo = stack.audit
    app.state.config_service = SimpleNamespace(repository=stack.config)
    user = {"role": Role.DOCTOR}
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(7, f"{user['role'].value}@h.test", "U", user["role"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        client.user = user
        client.stack = stack
        yield client


async def add(stack, **kwargs) -> int:
    return (await stack.audit.insert(make_entry(**kwargs))).id


def as_role(api, role: Role) -> None:
    api.user["role"] = role


# ── permissions ───────────────────────────────────────────────────────────────

def test_permission_matrix_for_new_features():
    assert PERMISSIONS[Permission.FEEDBACK_WRITE] == {Role.DOCTOR, Role.NURSE}
    assert PERMISSIONS[Permission.FEEDBACK_READ] == {Role.ADMIN, Role.DOCTOR, Role.NURSE}
    assert PERMISSIONS[Permission.AUDIT_EXPORT] == {Role.ADMIN}
    assert PERMISSIONS[Permission.METRICS_READ] == {Role.ADMIN, Role.TECHNICIAN}
    assert PERMISSIONS[Permission.SYSTEM_READ] == set(Role)


# ── submitting feedback ───────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("role,allowed", [
    (Role.DOCTOR, True), (Role.NURSE, True), (Role.ADMIN, False), (Role.TECHNICIAN, False),
])
async def test_only_doctors_and_nurses_can_give_feedback(api, role, allowed):
    entry_id = await add(api.stack)
    as_role(api, role)
    resp = await api.post(f"/api/v1/audit/{entry_id}/feedback", json={"label": "FALSE_POSITIVE"})
    assert resp.status_code == (200 if allowed else 403), resp.text


@pytest.mark.asyncio
async def test_feedback_is_stored_with_reviewer_and_time(api):
    entry_id = await add(api.stack)
    resp = await api.post(
        f"/api/v1/audit/{entry_id}/feedback", json={"label": "TRUE_POSITIVE", "note": "ECG confirmed VF"}
    )
    body = resp.json()
    assert (body["feedback_label"], body["feedback_note"], body["feedback_by"]) == (
        "TRUE_POSITIVE", "ECG confirmed VF", "Doctor@h.test"
    )
    assert body["feedback_at"]
    fetched = (await api.get(f"/api/v1/audit/{entry_id}")).json()
    assert fetched["feedback_label"] == "TRUE_POSITIVE"


@pytest.mark.asyncio
async def test_feedback_changes_only_the_feedback_columns(api):
    entry_id = await add(api.stack, syndromes=["Hypoxic Episode"])
    before = (await api.get(f"/api/v1/audit/{entry_id}")).json()
    await api.post(f"/api/v1/audit/{entry_id}/feedback", json={"label": "UNCERTAIN"})
    after = (await api.get(f"/api/v1/audit/{entry_id}")).json()
    feedback_keys = {"feedback_label", "feedback_note", "feedback_by", "feedback_at"}
    assert {k: v for k, v in before.items() if k not in feedback_keys} == \
           {k: v for k, v in after.items() if k not in feedback_keys}
    assert before["feedback_label"] is None and after["feedback_label"] == "UNCERTAIN"


@pytest.mark.asyncio
async def test_later_review_replaces_the_earlier_one(api):
    entry_id = await add(api.stack)
    await api.post(f"/api/v1/audit/{entry_id}/feedback", json={"label": "FALSE_POSITIVE", "note": "first"})
    as_role(api, Role.NURSE)
    resp = await api.post(f"/api/v1/audit/{entry_id}/feedback", json={"label": "TRUE_POSITIVE"})
    assert resp.json()["feedback_label"] == "TRUE_POSITIVE"
    assert resp.json()["feedback_note"] is None
    assert resp.json()["feedback_by"] == "Nurse@h.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {}, {"label": "MAYBE"}, {"label": "true_positive"}, {"label": "TRUE_POSITIVE", "note": "x" * 2001},
    {"label": "TRUE_POSITIVE", "reviewer": "someone else"},
])
async def test_invalid_feedback_is_rejected(api, payload):
    entry_id = await add(api.stack)
    assert (await api.post(f"/api/v1/audit/{entry_id}/feedback", json=payload)).status_code == 422


@pytest.mark.asyncio
async def test_unknown_entry_is_404(api):
    assert (await api.post("/api/v1/audit/999/feedback", json={"label": "UNCERTAIN"})).status_code == 404


@pytest.mark.asyncio
async def test_suppressed_and_follow_up_rows_point_to_the_original(api):
    # As written by the engine: a follow-up shares its incident id; a suppressed repeat does not.
    older = await add(api.stack, when=utc(2026, 1, 10, 11), escalation_id="inc-0")
    original = await add(api.stack, when=utc(2026, 1, 10, 12), escalation_id="inc-1")
    follow_up = await add(api.stack, when=utc(2026, 1, 10, 12, 1), status="EMS_FOLLOW_UP", escalation_id="inc-1")
    suppressed = await add(api.stack, when=utc(2026, 1, 10, 12, 2), status="SUPPRESSED_COOLDOWN", escalation_id="inc-2")
    other_patient = await add(api.stack, patient="P9", when=utc(2026, 1, 10, 12, 1))
    for row_id in (suppressed, follow_up):
        resp = await api.post(f"/api/v1/audit/{row_id}/feedback", json={"label": "UNCERTAIN"})
        assert resp.status_code == 409
        assert f"entry {original} instead" in resp.json()["detail"], resp.json()
    assert older != original and other_patient != original
    orphan = await add(api.stack, patient="P-none", status="SUPPRESSED_COOLDOWN")
    resp = await api.post(f"/api/v1/audit/{orphan}/feedback", json={"label": "UNCERTAIN"})
    assert resp.status_code == 409 and "instead" not in resp.json()["detail"]


@pytest.mark.asyncio
async def test_rows_written_before_the_status_column_can_be_reviewed(api):
    entry_id = await add(api.stack, status=None)
    assert (await api.post(f"/api/v1/audit/{entry_id}/feedback", json={"label": "UNCERTAIN"})).status_code == 200


# ── statistics ────────────────────────────────────────────────────────────────

def test_summary_math_and_grouping():
    rows = [
        ("P1", '["Hypoxic Episode"]', "FALSE_POSITIVE"),
        ("P1", '["Hypoxic Episode"]', "FALSE_POSITIVE"),
        ("P1", '["Hypoxic Episode", "SIRS / Early Sepsis"]', "TRUE_POSITIVE"),
        ("P2", "[]", "UNCERTAIN"),
        ("P2", "[]", None),
        ("P3", '["SIRS / Early Sepsis"]', "TRUE_POSITIVE"),
    ]
    result = summarize_feedback(rows, {"P1": "icu", "P2": "icu"})
    assert result["overall"] == {
        "escalations": 6, "reviewed": 5, "true_positive": 2, "false_positive": 2,
        "uncertain": 1, "false_positive_rate": 0.5,
    }
    by_patient = {r["key"]: r for r in result["by_patient"]}
    assert by_patient["P1"]["false_positive_rate"] == round(2 / 3, 4)
    assert by_patient["P2"]["false_positive_rate"] is None            # only UNCERTAIN so far
    assert by_patient["P2"]["escalations"] == 2 and by_patient["P2"]["reviewed"] == 1
    by_ward = {r["key"]: r for r in result["by_ward"]}
    assert by_ward["icu"]["escalations"] == 5 and by_ward[UNASSIGNED_WARD]["escalations"] == 1
    by_syndrome = {r["key"]: r for r in result["by_syndrome"]}
    assert by_syndrome["Hypoxic Episode"]["escalations"] == 3
    assert by_syndrome["SIRS / Early Sepsis"]["escalations"] == 2
    assert by_syndrome[NO_SYNDROME]["escalations"] == 2
    assert sum(r["escalations"] for r in result["by_syndrome"]) == 7   # one row counts twice


def test_summary_of_nothing_and_of_bad_json():
    empty = summarize_feedback([], {})
    assert empty["overall"]["false_positive_rate"] is None and empty["by_patient"] == []
    odd = summarize_feedback([("P1", "not json", "TRUE_POSITIVE"), ("P1", None, None)], {})
    assert odd["by_syndrome"][0]["key"] == NO_SYNDROME


@pytest.mark.asyncio
async def test_stats_endpoint_only_counts_original_escalations_in_the_window(api):
    stack = api.stack
    await stack.config.set_ward("P1", "icu")
    a = await add(stack, patient="P1", when=utc(2026, 1, 10), syndromes=["Hypoxic Episode"], escalation_id="a")
    await add(stack, patient="P1", when=utc(2026, 1, 10), status="SUPPRESSED_COOLDOWN", escalation_id="a")
    await add(stack, patient="P1", when=utc(2026, 1, 10), status="EMS_FOLLOW_UP", escalation_id="a")
    b = await add(stack, patient="P2", when=utc(2026, 2, 20), syndromes=[])
    await api.post(f"/api/v1/audit/{a}/feedback", json={"label": "FALSE_POSITIVE"})
    await api.post(f"/api/v1/audit/{b}/feedback", json={"label": "TRUE_POSITIVE"})

    everything = (await api.get("/api/v1/audit/feedback/stats")).json()
    assert everything["overall"]["escalations"] == 2 and everything["overall"]["false_positive_rate"] == 0.5
    assert {r["key"] for r in everything["by_ward"]} == {"icu", UNASSIGNED_WARD}

    january = (await api.get("/api/v1/audit/feedback/stats", params={"start": "2026-01-01", "end": "2026-01-31"})).json()
    assert january["overall"]["escalations"] == 1 and january["overall"]["false_positive_rate"] == 1.0
    assert january["window"]["end_exclusive"].startswith("2026-02-01")
    assert (await api.get("/api/v1/audit/feedback/stats", params={"start": "nope"})).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("role,expected", [
    (Role.ADMIN, 200), (Role.DOCTOR, 200), (Role.NURSE, 200), (Role.TECHNICIAN, 403),
])
async def test_stats_permissions(api, role, expected):
    as_role(api, role)
    assert (await api.get("/api/v1/audit/feedback/stats")).status_code == expected


# ── export ────────────────────────────────────────────────────────────────────

RANGE = {"start": "2026-01-01", "end": "2026-01-31"}


@pytest.mark.asyncio
@pytest.mark.parametrize("role,expected", [
    (Role.ADMIN, 200), (Role.DOCTOR, 403), (Role.NURSE, 403), (Role.TECHNICIAN, 403),
])
async def test_only_admin_can_export(api, role, expected):
    as_role(api, role)
    assert (await api.get("/api/v1/audit/export", params=RANGE)).status_code == expected


@pytest.mark.asyncio
async def test_export_csv_range_is_inclusive_of_the_end_date(api):
    as_role(api, Role.ADMIN)
    stack = api.stack
    await add(stack, patient="P1", when=utc(2025, 12, 31, 23, 59))      # before
    first = await add(stack, patient="P1", when=utc(2026, 1, 1, 0, 0))
    last = await add(stack, patient="P2", when=utc(2026, 1, 31, 23, 59))
    await add(stack, patient="P3", when=utc(2026, 2, 1, 0, 0))          # after
    resp = await api.get("/api/v1/audit/export", params=RANGE)
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"] and ".csv" in resp.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert [int(r["id"]) for r in rows] == [first, last]
    assert rows[0]["patient_id"] == "P1" and rows[0]["shal_band"] == "CRITICAL"
    assert json.loads(rows[0]["vitals_snapshot"]) == {"heart_rate": 150}


@pytest.mark.asyncio
async def test_export_json_with_feedback_and_ward(api):
    as_role(api, Role.ADMIN)
    stack = api.stack
    await stack.config.set_ward("P1", "icu")
    entry_id = await add(stack, patient="P1")
    api.user["role"] = Role.DOCTOR
    await api.post(f"/api/v1/audit/{entry_id}/feedback", json={"label": "FALSE_POSITIVE", "note": "sensor slipped"})
    as_role(api, Role.ADMIN)
    resp = await api.get("/api/v1/audit/export", params={**RANGE, "format": "json"})
    body = resp.json()
    assert resp.headers["content-type"].startswith("application/json") and body["count"] == 1
    entry = body["entries"][0]
    assert entry["ward_id"] == "icu" and entry["feedback_label"] == "FALSE_POSITIVE"
    assert entry["feedback_note"] == "sensor slipped"


@pytest.mark.asyncio
async def test_export_filters_by_patient_and_ward(api):
    as_role(api, Role.ADMIN)
    stack = api.stack
    await stack.config.set_ward("P1", "icu")
    await stack.config.set_ward("P2", "icu")
    await stack.config.set_ward("P3", "ward-b")
    for p in ("P1", "P2", "P3"):
        await add(stack, patient=p)

    async def patients(**params):
        body = (await api.get("/api/v1/audit/export", params={**RANGE, "format": "json", **params})).json()
        return sorted(e["patient_id"] for e in body["entries"])

    assert await patients() == ["P1", "P2", "P3"]
    assert await patients(patient_id="P2") == ["P2"]
    assert await patients(ward_id="icu") == ["P1", "P2"]
    assert await patients(ward_id="icu", patient_id="P1") == ["P1"]
    assert await patients(ward_id="icu", patient_id="P3") == []         # P3 is not on that ward
    assert await patients(ward_id="no-such-ward") == []


@pytest.mark.asyncio
async def test_export_validation_and_row_cap(api, monkeypatch):
    as_role(api, Role.ADMIN)
    assert (await api.get("/api/v1/audit/export")).status_code == 422                       # range is required
    assert (await api.get("/api/v1/audit/export", params={"start": "x", "end": "2026-01-02"})).status_code == 422
    assert (await api.get("/api/v1/audit/export", params={"start": "2026-02-01", "end": "2026-01-01"})).status_code == 422
    assert (await api.get("/api/v1/audit/export", params={**RANGE, "format": "xml"})).status_code == 422
    for _ in range(3):
        await add(api.stack)
    monkeypatch.setenv("AUDIT_EXPORT_MAX_ROWS", "2")
    resp = await api.get("/api/v1/audit/export", params=RANGE)
    assert resp.status_code == 413 and "narrow" in resp.json()["detail"]
    monkeypatch.setenv("AUDIT_EXPORT_MAX_ROWS", "3")
    assert (await api.get("/api/v1/audit/export", params=RANGE)).status_code == 200


@pytest.mark.asyncio
async def test_export_csv_neutralises_formula_cells(api):
    as_role(api, Role.ADMIN)
    entry_id = await add(api.stack)
    api.user["role"] = Role.DOCTOR
    await api.post(f"/api/v1/audit/{entry_id}/feedback", json={"label": "UNCERTAIN", "note": "=HYPERLINK(\"http://evil\")"})
    as_role(api, Role.ADMIN)
    row = list(csv.DictReader(io.StringIO((await api.get("/api/v1/audit/export", params=RANGE)).text)))[0]
    assert row["feedback_note"].startswith("'=")


@pytest.mark.asyncio
async def test_export_is_logged(api, caplog):
    as_role(api, Role.ADMIN)
    with caplog.at_level("WARNING", logger="app.api.routes.audit"):
        await api.get("/api/v1/audit/export", params={**RANGE, "patient_id": "P1"})
    assert any("AUDIT EXPORT by user 7" in r.message and "patient=P1" in r.message for r in caplog.records)


def test_date_parsing():
    assert _parse_when("2026-01-31", "end", end=True) == utc(2026, 2, 1)
    assert _parse_when("2026-01-31", "start", end=False) == utc(2026, 1, 31)
    assert _parse_when("2026-01-31T10:00:00Z", "x", end=True) == utc(2026, 1, 31, 10)
    assert _parse_when("2026-01-31T10:00:00", "x", end=False) == utc(2026, 1, 31, 10)   # naive = UTC
    assert _parse_when(None, "x", end=True) is None and _parse_when("", "x", end=True) is None


# ── migration ─────────────────────────────────────────────────────────────────

def test_feedback_columns_are_added_to_an_existing_table(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE audit_log (id INTEGER PRIMARY KEY, patient_id VARCHAR(100))"))
        conn.execute(text("INSERT INTO audit_log (patient_id) VALUES ('OLD')"))
        add_missing_columns(conn)
        add_missing_columns(conn)                                   # idempotent
        columns = {c["name"] for c in inspect(conn).get_columns("audit_log")}
        assert {"feedback_label", "feedback_note", "feedback_by", "feedback_at", "escalation_id"} <= columns
        assert conn.execute(text("SELECT patient_id, feedback_label FROM audit_log")).one() == ("OLD", None)
