"""
Configuration management (Admin only).

GET            /api/v1/config                                  — all stored overrides
GET            /api/v1/config/defaults                         — built-in defaults
GET PUT DELETE /api/v1/config/hospital
GET PUT DELETE /api/v1/config/wards/{ward_id}
GET PUT DELETE /api/v1/config/patients/{patient_id}
GET            /api/v1/config/patients/{patient_id}/effective  — resolved result
PUT DELETE     /api/v1/config/patients/{patient_id}/ward       — ward assignment

PUT replaces the whole override document for that scope.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field

from app.api.auth import CurrentUser, require
from app.core.security import Permission
from app.db.config_repository import HOSPITAL, HOSPITAL_SCOPE_ID, PATIENT, WARD
from app.models.clinical_config import DEFAULT_CONFIG, ConfigOverrides, has_no_alert_channel

logger = logging.getLogger(__name__)

_ID_PATTERN = r"^[A-Za-z0-9_.\-]{1,100}$"
_admin = require(Permission.CONFIG_MANAGE)

router = APIRouter(prefix="/api/v1/config", tags=["config"], dependencies=[Depends(_admin)])


class WardAssignment(BaseModel):
    ward_id: str = Field(pattern=_ID_PATTERN)


def _serialize(row) -> dict:
    return {
        "scope": row.scope,
        "scope_id": None if row.scope == HOSPITAL else row.scope_id,
        "overrides": row.overrides,
        "revision": row.revision,
        "updated_by": row.updated_by,
        "updated_at": row.updated_at.isoformat(),
    }


async def _read(request: Request, scope: str, scope_id: str) -> dict:
    row = await request.app.state.config_service.repository.get(scope, scope_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No overrides stored for this scope")
    return _serialize(row)


async def _reject_unacknowledged_zero_alerting(
    service, scope: str, scope_id: str, new: ConfigOverrides
) -> None:
    """
    A config that leaves any patient with no alert channel is only accepted when the
    document that causes it carries all_channels_disabled_confirmed=true.
    """
    repo = service.repository
    docs = {(r.scope, r.scope_id): ConfigOverrides.model_validate(r.overrides) for r in await repo.list()}
    docs[(scope, scope_id)] = new
    wards = await repo.list_assignments()
    hospital = docs.get((HOSPITAL, HOSPITAL_SCOPE_ID))

    # (label, key of the document that owns the result, layers applied in order)
    targets: list[tuple[str, tuple[str, str], list[ConfigOverrides]]] = []
    if hospital is not None:
        targets.append(("hospital", (HOSPITAL, HOSPITAL_SCOPE_ID), [hospital]))
    for (s, sid), doc in docs.items():
        if s == WARD:
            targets.append((f"ward '{sid}'", (s, sid), [d for d in (hospital, doc) if d]))
        elif s == PATIENT:
            ward_doc = docs.get((WARD, wards.get(sid, "")))
            targets.append((f"patient '{sid}'", (s, sid), [d for d in (hospital, ward_doc, doc) if d]))

    def affected(key: tuple[str, str], label: str) -> bool:
        if scope == HOSPITAL:
            return True
        if scope == WARD:
            return key == (WARD, scope_id) or (key[0] == PATIENT and wards.get(key[1]) == scope_id)
        return key == (scope, scope_id)

    offenders = [
        label for label, key, layers in targets
        if affected(key, label) and has_no_alert_channel(layers)
        and docs[key].all_channels_disabled_confirmed is not True
    ]
    if offenders:
        raise HTTPException(
            status_code=422,
            detail=(
                "This configuration disables every alert channel (sms, voice, email, fcm, ems) for: "
                + ", ".join(offenders)
                + ". Those patients would never be alerted. If that is intended, resubmit the "
                  "document with \"all_channels_disabled_confirmed\": true."
            ),
        )


async def _write(
    request: Request, scope: str, scope_id: str, body: ConfigOverrides, user: CurrentUser
) -> dict:
    service = request.app.state.config_service
    await _reject_unacknowledged_zero_alerting(service, scope, scope_id, body)
    row = await service.repository.upsert(scope, scope_id, body.to_storage(), user.email)
    service.invalidate()
    logger.info("Config %s/%s set to revision %d by user %d", scope, scope_id, row.revision, user.id)
    return _serialize(row)


async def _remove(request: Request, scope: str, scope_id: str, user: CurrentUser) -> dict:
    service = request.app.state.config_service
    if not await service.repository.delete(scope, scope_id):
        raise HTTPException(status_code=404, detail="No overrides stored for this scope")
    service.invalidate()
    logger.info("Config %s/%s deleted by user %d", scope, scope_id, user.id)
    return {"status": "deleted"}


@router.get("")
async def list_configs(request: Request):
    rows = await request.app.state.config_service.repository.list()
    return {"configs": [_serialize(r) for r in rows]}


@router.get("/defaults")
async def defaults():
    return DEFAULT_CONFIG.model_dump(mode="json", exclude_none=True)


# ── Hospital ──────────────────────────────────────────────────────────────────

@router.get("/hospital")
async def get_hospital(request: Request):
    return await _read(request, HOSPITAL, HOSPITAL_SCOPE_ID)


@router.put("/hospital")
async def put_hospital(request: Request, body: ConfigOverrides, user: CurrentUser = Depends(_admin)):
    return await _write(request, HOSPITAL, HOSPITAL_SCOPE_ID, body, user)


@router.delete("/hospital")
async def delete_hospital(request: Request, user: CurrentUser = Depends(_admin)):
    return await _remove(request, HOSPITAL, HOSPITAL_SCOPE_ID, user)


# ── Wards ─────────────────────────────────────────────────────────────────────

@router.get("/wards/{ward_id}")
async def get_ward_config(request: Request, ward_id: str = Path(pattern=_ID_PATTERN)):
    return await _read(request, WARD, ward_id)


@router.put("/wards/{ward_id}")
async def put_ward_config(
    request: Request, body: ConfigOverrides,
    ward_id: str = Path(pattern=_ID_PATTERN), user: CurrentUser = Depends(_admin),
):
    return await _write(request, WARD, ward_id, body, user)


@router.delete("/wards/{ward_id}")
async def delete_ward_config(
    request: Request, ward_id: str = Path(pattern=_ID_PATTERN), user: CurrentUser = Depends(_admin)
):
    return await _remove(request, WARD, ward_id, user)


# ── Patients ──────────────────────────────────────────────────────────────────

@router.get("/patients/{patient_id}")
async def get_patient_config(request: Request, patient_id: str = Path(pattern=_ID_PATTERN)):
    return await _read(request, PATIENT, patient_id)


@router.put("/patients/{patient_id}")
async def put_patient_config(
    request: Request, body: ConfigOverrides,
    patient_id: str = Path(pattern=_ID_PATTERN), user: CurrentUser = Depends(_admin),
):
    return await _write(request, PATIENT, patient_id, body, user)


@router.delete("/patients/{patient_id}")
async def delete_patient_config(
    request: Request, patient_id: str = Path(pattern=_ID_PATTERN), user: CurrentUser = Depends(_admin)
):
    return await _remove(request, PATIENT, patient_id, user)


@router.get("/patients/{patient_id}/effective")
async def effective_config(request: Request, patient_id: str = Path(pattern=_ID_PATTERN)):
    service = request.app.state.config_service
    service.invalidate()
    resolved = await service.resolve(patient_id)
    if resolved.degraded:
        raise HTTPException(status_code=503, detail="Configuration database unavailable")
    return {
        "patient_id": patient_id,
        "ward_id": resolved.ward_id,
        "layers": list(resolved.layers),
        "config": resolved.config.model_dump(mode="json", exclude_none=True),
    }


@router.put("/patients/{patient_id}/ward")
async def assign_ward(
    request: Request, body: WardAssignment,
    patient_id: str = Path(pattern=_ID_PATTERN), user: CurrentUser = Depends(_admin),
):
    service = request.app.state.config_service
    await service.repository.set_ward(patient_id, body.ward_id)
    service.invalidate()
    logger.info("Patient %s assigned to ward %s by user %d", patient_id, body.ward_id, user.id)
    return {"patient_id": patient_id, "ward_id": body.ward_id}


@router.delete("/patients/{patient_id}/ward")
async def unassign_ward(
    request: Request, patient_id: str = Path(pattern=_ID_PATTERN), user: CurrentUser = Depends(_admin)
):
    service = request.app.state.config_service
    if not await service.repository.clear_ward(patient_id):
        raise HTTPException(status_code=404, detail="Patient is not assigned to a ward")
    service.invalidate()
    logger.info("Patient %s removed from ward by user %d", patient_id, user.id)
    return {"status": "removed"}
