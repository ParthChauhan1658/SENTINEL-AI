"""
SQLAlchemy 2.0 ORM models for SENTINEL.
AuditLogEntry rows are only ever inserted by the application; the single exception is the
four feedback_* columns, which a clinician's review fills in later. Nothing in the database
enforces this (see COMPLIANCE.md: audit-log immutability is not guaranteed).
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


class User(Base):
    """Login account. Roles are defined in app.core.security.Role."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ClinicalConfigRow(Base):
    """Configuration overrides for one scope (hospital, ward or patient)."""

    __tablename__ = "clinical_config"
    __table_args__ = (UniqueConstraint("scope", "scope_id", name="uq_clinical_config_scope"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(10), nullable=False)
    scope_id: Mapped[str] = mapped_column(String(100), nullable=False)
    overrides: Mapped[dict] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str] = mapped_column(String(254), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PatientWard(Base):
    """Which ward a patient is on (vital readings do not carry a ward)."""

    __tablename__ = "patient_ward"

    patient_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    ward_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)


class AuditLogEntry(Base):
    """Audit record written after every escalation (append-only by convention, not enforced)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # Identifiers
    patient_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(100), nullable=False)
    reading_id: Mapped[str] = mapped_column(String(100), nullable=False)

    # Timing
    escalated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    # Risk assessment
    final_score: Mapped[float] = mapped_column(Float, nullable=False)
    shal_band: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    hard_override_active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    hard_override_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    # LLM reasoning
    decision_source: Mapped[str] = mapped_column(String(30), nullable=False)
    reasoning_summary: Mapped[str] = mapped_column(Text, nullable=False)
    llm_thinking_chain: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    differential_diagnoses: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON
    confidence: Mapped[float] = mapped_column(Float, nullable=False)

    # Groups every audit row of one incident (e.g. an escalation and its late EMS outcome)
    escalation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)

    # DISPATCHED | SUPPRESSED_COOLDOWN (nullable: rows written before this column existed)
    escalation_status: Mapped[Optional[str]] = mapped_column(
        String(30), nullable=True, default="DISPATCHED"
    )

    # Clinician review of this escalation (the only columns ever updated after insert).
    # feedback_label: TRUE_POSITIVE | FALSE_POSITIVE | UNCERTAIN
    feedback_label: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, index=True)
    feedback_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    feedback_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    feedback_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Configuration layers that scored the reading, e.g. "hospital@2,ward:icu@1"
    config_applied: Mapped[Optional[str]] = mapped_column(String(400), nullable=True)

    # Actions taken
    ems_dispatched: Mapped[bool] = mapped_column(Boolean, default=False)
    sms_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    email_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    fcm_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    appointment_booked: Mapped[bool] = mapped_column(Boolean, default=False)

    # Action results
    ems_response_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    appointment_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    actions_latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Snapshots stored as JSON strings
    vitals_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    syndromes_fired: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    trends_fired: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Fall protocol
    fall_event_type: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)

    __table_args__ = (
        Index("ix_audit_patient_time", "patient_id", "escalated_at"),
    )
