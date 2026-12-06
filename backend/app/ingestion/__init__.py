"""
Pluggable vitals ingestion. See base.VitalsSourceAdapter.

To add an integration: subclass VitalsSourceAdapter and register it in
HTTP_ADAPTERS; it is then served at POST /api/v1/vitals/ingest/{name}.
"""

from app.ingestion.base import AdapterError, VitalsSourceAdapter
from app.ingestion.canonical import RestJsonAdapter, WebSocketJsonAdapter
from app.ingestion.csv_row import CsvRowAdapter
from app.ingestion.flat_telemetry import FlatTelemetryAdapter

HTTP_ADAPTERS: dict[str, VitalsSourceAdapter] = {
    adapter.name: adapter for adapter in (FlatTelemetryAdapter(),)
}

__all__ = [
    "AdapterError",
    "CsvRowAdapter",
    "FlatTelemetryAdapter",
    "HTTP_ADAPTERS",
    "RestJsonAdapter",
    "VitalsSourceAdapter",
    "WebSocketJsonAdapter",
]
