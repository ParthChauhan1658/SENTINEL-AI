"""
DataSimulator — CSV replay engine.
Reads the 28-column synthetic dataset and streams VitalReading objects
at a configurable interval via asyncio tasks.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional

import pandas as pd

from app.core.constants import SIMULATOR_DEFAULT_INTERVAL_SECONDS
from app.core.redis_client import RedisClient
from app.ingestion.csv_row import CsvRowAdapter
from app.models.vitals import VitalReading

logger = logging.getLogger(__name__)


# ── Exceptions ────────────────────────────────────────────────────────────────

class SimulatorAlreadyRunning(Exception):
    def __init__(self, patient_id: str) -> None:
        super().__init__(f"Simulator already running for patient '{patient_id}'")
        self.patient_id = patient_id


# ── Stats dataclass ───────────────────────────────────────────────────────────

@dataclass
class SimulatorStats:
    patient_id: str
    ticks_sent: int = 0
    elapsed_seconds: float = 0.0
    current_row_index: int = 0
    total_rows: int = 0
    is_running: bool = False


# ── DataSimulator ─────────────────────────────────────────────────────────────

class DataSimulator:
    def __init__(self, redis_client: RedisClient) -> None:
        self._redis = redis_client
        self._tasks: dict[str, asyncio.Task] = {}
        self._stats: dict[str, SimulatorStats] = {}

    # ── Public API ────────────────────────────────────────────────────────────

    async def start(
        self,
        patient_id: str,
        csv_path: str,
        on_reading: Callable[[VitalReading], Awaitable[None]],
        interval_seconds: float = SIMULATOR_DEFAULT_INTERVAL_SECONDS,
        loop: bool = True,
    ) -> None:
        if patient_id in self._tasks and not self._tasks[patient_id].done():
            raise SimulatorAlreadyRunning(patient_id)

        readings = self._load_csv(csv_path, patient_id)
        if not readings:
            logger.warning("[%s] No valid readings loaded from %s", patient_id, csv_path)
            return

        stats = SimulatorStats(
            patient_id=patient_id,
            total_rows=len(readings),
            is_running=True,
        )
        self._stats[patient_id] = stats

        task = asyncio.create_task(
            self._replay_loop(patient_id, readings, on_reading, interval_seconds, loop, stats),
            name=f"simulator-{patient_id}",
        )
        self._tasks[patient_id] = task
        logger.info(
            "[%s] Simulator started — %d rows, interval=%.2fs, loop=%s",
            patient_id, len(readings), interval_seconds, loop,
        )

    async def stop(self, patient_id: str) -> None:
        task = self._tasks.get(patient_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks.pop(patient_id, None)
        if patient_id in self._stats:
            self._stats[patient_id].is_running = False
        logger.info("[%s] Simulator stopped", patient_id)

    def is_running(self, patient_id: str) -> bool:
        task = self._tasks.get(patient_id)
        return task is not None and not task.done()

    def active_patients(self) -> list[str]:
        return [pid for pid, task in self._tasks.items() if not task.done()]

    def get_stats(self, patient_id: str) -> Optional[SimulatorStats]:
        return self._stats.get(patient_id)

    # ── Internal replay loop ──────────────────────────────────────────────────

    async def _replay_loop(
        self,
        patient_id: str,
        readings: list[VitalReading],
        on_reading: Callable[[VitalReading], Awaitable[None]],
        interval_seconds: float,
        loop: bool,
        stats: SimulatorStats,
    ) -> None:
        start = asyncio.get_event_loop().time()
        idx = 0
        try:
            while True:
                if idx >= len(readings):
                    if loop:
                        idx = 0
                    else:
                        break

                reading = readings[idx]
                stats.current_row_index = idx

                try:
                    await on_reading(reading)
                except Exception as exc:
                    logger.error("[%s] Callback error at row %d: %s", patient_id, idx, exc)

                stats.ticks_sent += 1
                stats.elapsed_seconds = asyncio.get_event_loop().time() - start
                idx += 1

                await asyncio.sleep(interval_seconds)

        except asyncio.CancelledError:
            logger.info("[%s] Replay loop cancelled", patient_id)
        finally:
            stats.is_running = False
            if not loop:
                await self.stop(patient_id)

    # ── CSV loading ───────────────────────────────────────────────────────────

    def _load_csv(self, csv_path: str, patient_id: str) -> list[VitalReading]:
        try:
            df = pd.read_csv(csv_path)
        except Exception as exc:
            logger.error("[%s] Failed to read CSV %s: %s", patient_id, csv_path, exc)
            return []

        adapter = CsvRowAdapter(patient_id=patient_id)
        readings: list[VitalReading] = []
        for i, row in df.iterrows():
            try:
                readings.append(adapter.normalize(row))
            except Exception as exc:
                logger.warning("[%s] Row %d parse error: %s", patient_id, i, exc)

        logger.info("[%s] Loaded %d / %d rows from %s", patient_id, len(readings), len(df), csv_path)
        return readings
