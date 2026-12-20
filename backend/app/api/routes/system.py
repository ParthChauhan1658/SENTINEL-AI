"""
Operational metrics.

GET /metrics                 — Prometheus text format (Admin/Technician token, or METRICS_TOKEN)
GET /api/v1/system/summary   — the same numbers as JSON for the System Health page
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse

from app.api.auth import require, require_metrics
from app.core.metrics import metrics, probe_db_pool, probe_redis, render_prometheus
from app.core.security import Permission
from app.db import database

router = APIRouter(tags=["system"])

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


async def _runtime(request: Request) -> dict:
    return {
        "redis": await probe_redis(request.app.state.redis_client),
        "db_pool": probe_db_pool(database.engine),
    }


@router.get("/metrics", dependencies=[Depends(require_metrics)], response_class=PlainTextResponse)
async def prometheus_metrics(request: Request):
    body = render_prometheus(metrics.snapshot(), await _runtime(request))
    return PlainTextResponse(body, media_type=PROMETHEUS_CONTENT_TYPE)


@router.get("/api/v1/system/summary", dependencies=[Depends(require(Permission.SYSTEM_READ))])
async def system_summary(request: Request):
    runtime = await _runtime(request)
    redis = runtime["redis"]
    runtime["redis"] = {
        "up": redis["up"],
        "ping_ms": round(redis["ping_seconds"] * 1000, 2) if redis["ping_seconds"] is not None else None,
    }
    return metrics.summary(runtime)
