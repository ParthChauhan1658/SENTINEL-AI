"""
Audit log query routes.

GET  /api/v1/audit                         — paginated list of recent entries
GET  /api/v1/audit/{entry_id}              — single entry by primary key
GET  /api/v1/audit/patient/{patient_id}/latest — most recent entries for a patient
GET  /api/v1/audit/incident/{escalation_id}    — every row of one incident
POST /api/v1/audit/{entry_id}/feedback     — clinician review (Doctor, Nurse)
GET  /api/v1/audit/feedback/stats          — false-positive rates by patient, ward, syndrome
GET  /api/v1/audit/export                  — CSV or JSON download (Admin)
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from app.api.auth import CurrentUser, require
from app.core.constants import AUDIT_QUERY_LIMIT_DEFAULT
from app.core.security import Permission
from app.models.feedback import FeedbackRequest
from app.services.feedback_stats import summarize_feedback

logger = logging.getLogger(__name__)

EXPORT_MAX_ROWS_ENV = "AUDIT_EXPORT_MAX_ROWS"
EXPORT_MAX_ROWS_DEFAULT = 50_000

# Every audit route requires audit access.
router = APIRouter(dependencies=[Depends(require(Permission.AUDIT_READ))])


def _serialize(entry) -> dict:
    """Convert AuditLogEntry ORM object to a plain serialisable dict."""
    return {
        "id":                   entry.id,
        "patient_id":           entry.patient_id,
        "session_id":           entry.session_id,
        "reading_id":           entry.reading_id,
        "escalated_at":         entry.escalated_at.isoformat() if entry.escalated_at else None,
        "config_applied":       entry.config_applied,
        "escalation_id":        entry.escalation_id,
        "escalation_status":    entry.escalation_status or "DISPATCHED",
        "feedback_label":       entry.feedback_label,
        "feedback_note":        entry.feedback_note,
        "feedback_by":          entry.feedback_by,
        "feedback_at":          entry.feedback_at.isoformat() if entry.feedback_at else None,
        "final_score":          entry.final_score,
        "shal_band":            entry.shal_band,
        "hard_override_active": entry.hard_override_active,
        "hard_override_type":   entry.hard_override_type,
        "decision_source":      entry.decision_source,
        "reasoning_summary":    entry.reasoning_summary,
        "llm_thinking_chain":   entry.llm_thinking_chain,
        "differential_diagnoses": entry.differential_diagnoses,  # JSON string
        "confidence":           entry.confidence,
        "ems_dispatched":       entry.ems_dispatched,
        "sms_sent":             entry.sms_sent,
        "email_sent":           entry.email_sent,
        "fcm_sent":             entry.fcm_sent,
        "appointment_booked":   entry.appointment_booked,
        "ems_response_code":    entry.ems_response_code,
        "appointment_id":       entry.appointment_id,
        "actions_latency_ms":   entry.actions_latency_ms,
        "vitals_snapshot":      entry.vitals_snapshot,   # JSON string
        "syndromes_fired":      entry.syndromes_fired,   # JSON string
        "trends_fired":         entry.trends_fired,      # JSON string
        "fall_event_type":      entry.fall_event_type,
    }


@router.get("/api/v1/audit")
async def list_audit(
    request: Request,
    limit: int = AUDIT_QUERY_LIMIT_DEFAULT,
    offset: int = 0,
):
    """Return the most recent audit log entries across all patients (newest first)."""
    audit_repo = request.app.state.audit_repo
    entries = await audit_repo.get_recent(limit=limit)
    return {"count": len(entries), "entries": [_serialize(e) for e in entries]}


@router.get("/api/v1/audit/patient/{patient_id}/latest")
async def patient_audit_latest(
    patient_id: str,
    request: Request,
    limit: int = 10,
    offset: int = 0,
):
    """Return the most recent audit entries for a specific patient (newest first)."""
    audit_repo = request.app.state.audit_repo
    entries = await audit_repo.get_by_patient(
        patient_id, limit=limit, offset=offset
    )
    return {
        "patient_id": patient_id,
        "count": len(entries),
        "entries": [_serialize(e) for e in entries],
    }


@router.get("/api/v1/audit/incident/{escalation_id}")
async def get_incident(escalation_id: str, request: Request):
    """All audit rows of one incident: the escalation and any late follow-up outcome."""
    entries = await request.app.state.audit_repo.get_by_escalation_id(escalation_id)
    if not entries:
        raise HTTPException(status_code=404, detail=f"No incident {escalation_id}")
    return {"escalation_id": escalation_id, "count": len(entries),
            "entries": [_serialize(e) for e in entries]}


def _parse_when(value: Optional[str], name: str, *, end: bool) -> Optional[datetime]:
    """
    ISO date or datetime -> aware UTC datetime. A bare date means the whole day, so an
    `end` date is exclusive of the next day (2026-01-31 covers all of 31 January).
    """
    if value is None or value == "":
        return None
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            moment = datetime.combine(day + timedelta(days=1) if end else day, time.min)
        else:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(
            status_code=422, detail=f"'{name}' must be an ISO date or datetime, got '{value}'"
        )
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


@router.post("/api/v1/audit/{entry_id}/feedback")
async def submit_feedback(
    entry_id: int,
    body: FeedbackRequest,
    request: Request,
    user: CurrentUser = Depends(require(Permission.FEEDBACK_WRITE)),
):
    """
    A clinician marks an escalation TRUE_POSITIVE, FALSE_POSITIVE or UNCERTAIN, with an
    optional note. Only an original escalation can be reviewed; for a suppressed repeat or a
    late EMS follow-up row, review the escalation it belongs to.
    """
    audit_repo = request.app.state.audit_repo
    entry = await audit_repo.get_by_id(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Audit entry {entry_id} not found")
    if (entry.escalation_status or "DISPATCHED") != "DISPATCHED":
        original = None
        if entry.escalation_status == "EMS_FOLLOW_UP" and entry.escalation_id:
            # a late EMS outcome shares its incident with the escalation it belongs to
            for row in await audit_repo.get_by_escalation_id(entry.escalation_id):
                if (row.escalation_status or "DISPATCHED") == "DISPATCHED":
                    original = row.id
                    break
        elif entry.escalation_status == "SUPPRESSED_COOLDOWN":
            # a suppressed repeat is its own escalation; the one it repeated is the patient's
            # latest original escalation before it
            for row in await audit_repo.get_by_patient(entry.patient_id, limit=200):
                if (row.escalation_status or "DISPATCHED") == "DISPATCHED" and row.escalated_at <= entry.escalated_at:
                    original = row.id
                    break
        hint = f" Review entry {original} instead." if original else ""
        raise HTTPException(
            status_code=409,
            detail=f"Entry {entry_id} is a {entry.escalation_status} row, not an original escalation.{hint}",
        )
    updated = await audit_repo.set_feedback(entry_id, body.label.value, body.note, user.email)
    logger.info("Feedback %s on audit entry %d by user %d", body.label.value, entry_id, user.id)
    return _serialize(updated)


@router.get("/api/v1/audit/feedback/stats", dependencies=[Depends(require(Permission.FEEDBACK_READ))])
async def feedback_stats(
    request: Request,
    start: Optional[str] = Query(default=None, description="ISO date/datetime, inclusive"),
    end: Optional[str] = Query(default=None, description="ISO date/datetime; a bare date includes that day"),
):
    """
    False-positive rates from clinician feedback, grouped by patient, ward and syndrome.
    This only reports what was recorded: it does not retrain the Isolation Forest or change
    any threshold. See README, "Clinician feedback loop".
    """
    start_dt = _parse_when(start, "start", end=False)
    end_dt = _parse_when(end, "end", end=True)
    rows = await request.app.state.audit_repo.feedback_rows(start_dt, end_dt)
    wards = await request.app.state.config_service.repository.list_assignments()
    result = summarize_feedback(rows, wards)
    result["window"] = {
        "start": start_dt.isoformat() if start_dt else None,
        "end_exclusive": end_dt.isoformat() if end_dt else None,
    }
    return result


_EXPORT_COLUMNS = [
    "id", "escalation_id", "escalation_status", "patient_id", "ward_id", "session_id", "reading_id",
    "escalated_at", "shal_band", "final_score", "hard_override_active", "hard_override_type",
    "decision_source", "confidence", "reasoning_summary", "differential_diagnoses",
    "syndromes_fired", "trends_fired", "vitals_snapshot", "config_applied",
    "ems_dispatched", "sms_sent", "email_sent", "fcm_sent", "appointment_booked",
    "ems_response_code", "appointment_id", "actions_latency_ms", "fall_event_type",
    "feedback_label", "feedback_note", "feedback_by", "feedback_at",
]


def _csv_safe(value) -> str:
    """Stop spreadsheet programs from running a cell that starts like a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/api/v1/audit/export")
async def export_audit(
    request: Request,
    user: CurrentUser = Depends(require(Permission.AUDIT_EXPORT)),
    start: str = Query(description="ISO date/datetime, inclusive"),
    end: str = Query(description="ISO date/datetime; a bare date includes that whole day"),
    patient_id: Optional[str] = Query(default=None),
    ward_id: Optional[str] = Query(default=None, description="Patients currently assigned to this ward"),
    format: Literal["csv", "json"] = Query(default="csv"),
):
    """
    Admin-only download of audit rows (escalated_at in [start, end)), oldest first, with
    optional patient and ward filters. The export is logged with the user and filters, but
    that log is an ordinary application log, not a tamper-evident record.
    """
    start_dt = _parse_when(start, "start", end=False)
    end_dt = _parse_when(end, "end", end=True)
    if end_dt <= start_dt:
        raise HTTPException(status_code=422, detail="'end' must be after 'start'")

    ward_of: dict[str, str] = await request.app.state.config_service.repository.list_assignments()
    patient_ids: Optional[list[str]] = None
    if ward_id:
        patient_ids = [p for p, w in ward_of.items() if w == ward_id]
    if patient_id:
        patient_ids = [patient_id] if patient_ids is None or patient_id in patient_ids else []

    cap = int(os.getenv(EXPORT_MAX_ROWS_ENV, EXPORT_MAX_ROWS_DEFAULT))
    rows = [] if patient_ids == [] else await request.app.state.audit_repo.export_rows(
        start_dt, end_dt, patient_ids, cap + 1
    )
    if len(rows) > cap:
        raise HTTPException(
            status_code=413,
            detail=f"More than {cap} rows match; narrow the date range or add a filter.",
        )

    records = []
    for entry in rows:
        record = _serialize(entry)
        record["ward_id"] = ward_of.get(entry.patient_id)
        for field in ("syndromes_fired", "trends_fired", "vitals_snapshot"):
            record[field] = getattr(entry, field)
        records.append(record)

    logger.warning(
        "AUDIT EXPORT by user %d (%s): %d rows, %s..%s, patient=%s ward=%s format=%s",
        user.id, user.email, len(records), start_dt.isoformat(), end_dt.isoformat(),
        patient_id, ward_id, format,
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if format == "json":
        body = json.dumps({"count": len(records), "entries": records}, default=str)
        return Response(
            body, media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="audit-{stamp}.json"'},
        )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_EXPORT_COLUMNS)
    for record in records:
        writer.writerow([_csv_safe(record.get(col)) for col in _EXPORT_COLUMNS])
    return Response(
        buffer.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="audit-{stamp}.csv"'},
    )


@router.get("/api/v1/audit/{entry_id}")
async def get_audit_entry(entry_id: int, request: Request):
    """Return a single audit log entry by primary key."""
    audit_repo = request.app.state.audit_repo
    entry = await audit_repo.get_by_id(entry_id)
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail=f"Audit entry {entry_id} not found",
        )
    return _serialize(entry)
