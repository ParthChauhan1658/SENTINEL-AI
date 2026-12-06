"""
Persistence for per-hospital / per-ward / per-patient configuration.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import ClinicalConfigRow, PatientWard

HOSPITAL = "hospital"
WARD = "ward"
PATIENT = "patient"
HOSPITAL_SCOPE_ID = "*"


class ConfigRepository:
    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._session_factory = session_factory

    @staticmethod
    def _query(scope: str, scope_id: str):
        return select(ClinicalConfigRow).where(
            ClinicalConfigRow.scope == scope, ClinicalConfigRow.scope_id == scope_id
        )

    async def get(self, scope: str, scope_id: str) -> Optional[ClinicalConfigRow]:
        async with self._session_factory() as session:
            return await session.scalar(self._query(scope, scope_id))

    async def list(self) -> list[ClinicalConfigRow]:
        async with self._session_factory() as session:
            query = select(ClinicalConfigRow).order_by(
                ClinicalConfigRow.scope, ClinicalConfigRow.scope_id
            )
            return list((await session.scalars(query)).all())

    async def upsert(
        self, scope: str, scope_id: str, overrides: dict, updated_by: str
    ) -> ClinicalConfigRow:
        async with self._session_factory() as session:
            row = await session.scalar(self._query(scope, scope_id))
            if row is None:
                row = ClinicalConfigRow(scope=scope, scope_id=scope_id, revision=0)
                session.add(row)
            row.overrides = overrides
            row.revision += 1
            row.updated_by = updated_by
            row.updated_at = datetime.now(timezone.utc)
            await session.commit()
            await session.refresh(row)
            return row

    async def delete(self, scope: str, scope_id: str) -> bool:
        async with self._session_factory() as session:
            row = await session.scalar(self._query(scope, scope_id))
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True

    # ── Patient → ward assignment ─────────────────────────────────────────────

    async def list_assignments(self) -> dict[str, str]:
        async with self._session_factory() as session:
            rows = (await session.scalars(select(PatientWard))).all()
            return {r.patient_id: r.ward_id for r in rows}

    async def get_ward(self, patient_id: str) -> Optional[str]:
        async with self._session_factory() as session:
            row = await session.get(PatientWard, patient_id)
            return row.ward_id if row else None

    async def set_ward(self, patient_id: str, ward_id: str) -> None:
        async with self._session_factory() as session:
            await session.merge(PatientWard(patient_id=patient_id, ward_id=ward_id))
            await session.commit()

    async def clear_ward(self, patient_id: str) -> bool:
        async with self._session_factory() as session:
            row = await session.get(PatientWard, patient_id)
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True
