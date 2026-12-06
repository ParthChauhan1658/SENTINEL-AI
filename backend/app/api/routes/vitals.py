"""
REST + WebSocket routes for vital sign ingestion and fall acknowledgement.
POST /api/v1/vitals/ingest              — single canonical reading
POST /api/v1/vitals/ingest/{adapter}    — single record in a third-party format
POST /api/v1/fall/{patient_id}/acknowledge — acknowledge an active confirmed fall
WS   /ws/vitals/{patient_id}            — streaming ingestion with 30 s heartbeat watchdog
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)

from app.api.auth import require, require_ingest, websocket_may_ingest
from app.core.security import Permission
from app.ingestion import (
    HTTP_ADAPTERS,
    AdapterError,
    RestJsonAdapter,
    VitalsSourceAdapter,
    WebSocketJsonAdapter,
)

logger = logging.getLogger(__name__)
router = APIRouter()
_rest_adapter = RestJsonAdapter()
_websocket_adapter = WebSocketJsonAdapter()


def _accept(
    adapter: VitalsSourceAdapter,
    payload: dict,
    background_tasks: BackgroundTasks,
    request: Request,
) -> dict:
    try:
        reading = adapter.normalize(payload)
    except AdapterError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    background_tasks.add_task(request.app.state.pipeline.process, reading)
    return {
        "status":     "accepted",
        "reading_id": reading.reading_id,
        "patient_id": reading.patient_id,
        "timestamp":  reading.timestamp.isoformat(),
    }


@router.post("/api/v1/vitals/ingest", dependencies=[Depends(require_ingest)])
async def ingest_vital(
    background_tasks: BackgroundTasks,
    request: Request,
    payload: dict = Body(..., description="A VitalReading in canonical form"),
):
    """
    Accept a single VitalReading.
    All readings (including fall events) are processed as background tasks
    so the HTTP response returns immediately.
    """
    return _accept(_rest_adapter, payload, background_tasks, request)


@router.post("/api/v1/vitals/ingest/{adapter_name}", dependencies=[Depends(require_ingest)])
async def ingest_via_adapter(
    adapter_name: str,
    background_tasks: BackgroundTasks,
    request: Request,
    payload: dict = Body(..., description="A record in the named adapter's source format"),
):
    """Accept one record in a third-party format, e.g. /ingest/flat-telemetry."""
    adapter = HTTP_ADAPTERS.get(adapter_name)
    if adapter is None:
        raise HTTPException(status_code=404, detail=f"Unknown ingestion adapter '{adapter_name}'")
    return _accept(adapter, payload, background_tasks, request)


@router.get("/api/v1/vitals/latest/{patient_id}", dependencies=[Depends(require(Permission.VITALS_READ))])
async def get_latest_vitals(patient_id: str, request: Request):
    """
    Return the most recent raw VitalReading for a patient (cached in Redis, 30 s TTL).
    Includes latitude/longitude from the CSV wearable data.
    """
    redis = request.app.state.redis_client
    client = await redis.get_client()
    raw = await client.get(f"sentinel:vitals:{patient_id}:latest")
    if not raw:
        raise HTTPException(
            status_code=404,
            detail=f"No recent vitals cached for patient '{patient_id}' — simulator may not be running",
        )
    return json.loads(raw)


@router.post("/api/v1/fall/{patient_id}/acknowledge", dependencies=[Depends(require(Permission.FALL_ACKNOWLEDGE))])
async def acknowledge_fall(patient_id: str, request: Request):
    """
    Acknowledge an active confirmed fall for a patient.
    Stops the EMS countdown if the fall has been confirmed but not yet dispatched.
    Returns 200 if acknowledged, 404 if no active confirmed fall exists.
    """
    fall_protocol = getattr(request.app.state, "fall_protocol", None)
    if fall_protocol is None:
        raise HTTPException(status_code=503, detail="Fall protocol not initialised")

    acknowledged = await fall_protocol.acknowledge(patient_id)
    if not acknowledged:
        raise HTTPException(
            status_code=404,
            detail=f"No active confirmed fall found for patient {patient_id}",
        )
    return {"status": "acknowledged", "patient_id": patient_id}


@router.websocket("/ws/vitals/{patient_id}")
async def vitals_websocket(websocket: WebSocket, patient_id: str):
    """
    Streaming ingestion WebSocket.
    Heartbeat watchdog: no frame for 30 s → publish WEARABLE_DISCONNECTED and close.
    """
    if not await websocket_may_ingest(websocket):
        await websocket.close(code=1008)      # policy violation
        return
    await websocket.accept()
    pipeline = websocket.app.state.pipeline
    redis    = websocket.app.state.redis_client

    try:
        while True:
            try:
                data = await asyncio.wait_for(
                    websocket.receive_json(), timeout=30.0
                )
            except asyncio.TimeoutError:
                logger.warning("[%s] WebSocket heartbeat timeout — disconnecting", patient_id)
                await redis.publish_event(
                    f"actions:{patient_id}",
                    {"event": "WEARABLE_DISCONNECTED", "patient_id": patient_id},
                )
                await websocket.close()
                break

            try:
                reading = _websocket_adapter.normalize(data)
                await pipeline.process(reading)
            except Exception as exc:
                await websocket.send_json(
                    {"error": "invalid_reading", "detail": str(exc)}
                )

    except WebSocketDisconnect:
        logger.info("[%s] WebSocket client disconnected", patient_id)
