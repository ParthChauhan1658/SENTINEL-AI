"""
AuditRepository — all database operations for AuditLogEntry.
Append-only by convention: rows are inserted, and only the feedback_* columns are updated
afterwards. The database does not enforce this (see COMPLIANCE.md).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLogEntry
from app.models.assessment import RiskAssessment
from app.models.escalation import ActionStatus, EscalationResult
from app.models.reasoning import LLMReasoning, DecisionSource
from app.models.vitals import ProcessedReading

logger = logging.getLogger(__name__)


class AuditRepository:
    """Handles all DB writes and queries for AuditLogEntry."""

    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._session_factory = session_factory

    async def insert(self, entry: AuditLogEntry) -> AuditLogEntry:
        """
        Insert an immutable audit log entry.
        Rows are never rewritten; only the feedback_* columns are filled in later (set_feedback).
        """
        async with self._session_factory() as session:
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            return entry

    async def get_by_patient(
        self,
        patient_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditLogEntry]:
        """
        Retrieve audit entries for a patient, newest first.
        Uses ix_audit_patient_time index.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                select(AuditLogEntry)
                .where(AuditLogEntry.patient_id == patient_id)
                .order_by(desc(AuditLogEntry.escalated_at))
                .limit(limit)
                .offset(offset)
            )
            return list(result.scalars().all())

    async def get_recent(self, limit: int = 100) -> list[AuditLogEntry]:
        """Retrieve most recent audit entries across all patients."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(AuditLogEntry)
                .order_by(desc(AuditLogEntry.escalated_at))
                .limit(limit)
            )
            return list(result.scalars().all())

    async def get_by_escalation_id(self, escalation_id: str) -> list[AuditLogEntry]:
        """Every audit row of one incident, oldest first."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(AuditLogEntry)
                .where(AuditLogEntry.escalation_id == escalation_id)
                .order_by(AuditLogEntry.id)
            )
            return list(result.scalars().all())

    async def set_feedback(
        self, entry_id: int, label: str, note: Optional[str], reviewer: str
    ) -> Optional[AuditLogEntry]:
        """
        Record a clinician's review. This writes only the four feedback_* columns; every
        other column of an audit row stays as it was inserted. A later review replaces
        the earlier one (history is not kept).
        """
        async with self._session_factory() as session:
            entry = await session.get(AuditLogEntry, entry_id)
            if entry is None:
                return None
            entry.feedback_label = label
            entry.feedback_note = note
            entry.feedback_by = reviewer
            entry.feedback_at = datetime.now(timezone.utc)
            await session.commit()
            await session.refresh(entry)
            return entry

    @staticmethod
    def _primary_rows():
        """Original escalations: not suppressed repeats and not late follow-up rows."""
        return or_(
            AuditLogEntry.escalation_status.is_(None),
            AuditLogEntry.escalation_status == "DISPATCHED",
        )

    async def feedback_rows(
        self, start: Optional[datetime] = None, end: Optional[datetime] = None
    ) -> list[tuple[str, Optional[str], Optional[str]]]:
        """(patient_id, syndromes_fired JSON, feedback_label) of every original escalation."""
        query = select(
            AuditLogEntry.patient_id, AuditLogEntry.syndromes_fired, AuditLogEntry.feedback_label
        ).where(self._primary_rows())
        if start is not None:
            query = query.where(AuditLogEntry.escalated_at >= start)
        if end is not None:
            query = query.where(AuditLogEntry.escalated_at < end)
        async with self._session_factory() as session:
            return [tuple(r) for r in (await session.execute(query)).all()]

    async def export_rows(
        self,
        start: datetime,
        end: datetime,
        patient_ids: Optional[list[str]],
        limit: int,
    ) -> list[AuditLogEntry]:
        """Rows with start <= escalated_at < end, oldest first; at most `limit`."""
        query = (
            select(AuditLogEntry)
            .where(AuditLogEntry.escalated_at >= start, AuditLogEntry.escalated_at < end)
            .order_by(AuditLogEntry.escalated_at, AuditLogEntry.id)
            .limit(limit)
        )
        if patient_ids is not None:
            query = query.where(AuditLogEntry.patient_id.in_(patient_ids))
        async with self._session_factory() as session:
            return list((await session.execute(query)).scalars().all())

    async def get_by_id(self, entry_id: int) -> AuditLogEntry | None:
        """Retrieve a single AuditLogEntry by primary key."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(AuditLogEntry).where(AuditLogEntry.id == entry_id)
            )
            return result.scalar_one_or_none()

    async def build_entry(
        self,
        reasoning: LLMReasoning,
        assessment: RiskAssessment,
        processed: ProcessedReading,
        escalation_result: EscalationResult,
    ) -> AuditLogEntry:
        """
        Build AuditLogEntry from all pipeline outputs.
        JSON-serialises dicts, lists, and complex objects.
        """
        actions = escalation_result.actions

        def _action_taken(action_type: str) -> bool:
            for a in actions:
                if a.action_type == action_type and a.status == ActionStatus.SUCCESS:
                    return True
            return False

        ems_code: int | None = None
        appt_id: str | None = None
        for a in actions:
            if a.action_type == "EMS" and a.detail:
                try:
                    ems_code = int(a.detail.split("HTTP ")[-1][:3])
                except Exception:
                    pass
            if a.action_type == "APPOINTMENT" and a.status == ActionStatus.SUCCESS and a.detail:
                appt_id = a.detail

        diag_json = json.dumps(
            [d.model_dump() for d in reasoning.differential_diagnoses],
            default=str,
        )
        vitals_json = json.dumps(processed.validated_vitals, default=str)
        syndromes_json = json.dumps(assessment.sl3.syndromes_fired)
        trends_json = json.dumps(assessment.sl4.trends_fired)

        fall_event_type = processed.original.fall_event.value

        return AuditLogEntry(
            patient_id=reasoning.patient_id,
            escalation_id=escalation_result.escalation_id,
            config_applied=assessment.config_applied[:400],
            escalation_status=(
                ActionStatus.SUPPRESSED_COOLDOWN.value
                if any(a.status == ActionStatus.SUPPRESSED_COOLDOWN for a in actions)
                else "EMS_FOLLOW_UP" if escalation_result.follow_up
                else "DISPATCHED"
            ),
            session_id=reasoning.session_id,
            reading_id=reasoning.reading_id,
            escalated_at=datetime.now(timezone.utc),
            final_score=assessment.final_score,
            shal_band=assessment.shal_band.value,
            hard_override_active=assessment.hard_override_active,
            hard_override_type=assessment.hard_override_type,
            decision_source=reasoning.decision_source.value,
            reasoning_summary=reasoning.reasoning_summary,
            llm_thinking_chain=reasoning.thinking_chain,
            differential_diagnoses=diag_json,
            confidence=reasoning.confidence,
            ems_dispatched=_action_taken("EMS"),
            sms_sent=_action_taken("SMS"),
            email_sent=_action_taken("EMAIL"),
            fcm_sent=_action_taken("FCM"),
            appointment_booked=_action_taken("APPOINTMENT"),
            ems_response_code=ems_code,
            appointment_id=appt_id,
            actions_latency_ms=escalation_result.total_latency_ms,
            vitals_snapshot=vitals_json,
            syndromes_fired=syndromes_json,
            trends_fired=trends_json,
            fall_event_type=fall_event_type,
        )
