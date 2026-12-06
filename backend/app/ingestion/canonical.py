"""
REST and WebSocket sources, which already speak SENTINEL's canonical JSON.
"""

from __future__ import annotations

from typing import Any, Mapping

from app.ingestion.base import VitalsSourceAdapter


class CanonicalJsonAdapter(VitalsSourceAdapter):
    name = "canonical-json"

    def to_fields(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return dict(payload)


class RestJsonAdapter(CanonicalJsonAdapter):
    """POST /api/v1/vitals/ingest"""
    name = "rest"


class WebSocketJsonAdapter(CanonicalJsonAdapter):
    """WS /ws/vitals/{patient_id} — one JSON object per frame."""
    name = "websocket"
