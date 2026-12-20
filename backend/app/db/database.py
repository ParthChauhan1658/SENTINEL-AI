"""
Async PostgreSQL connection using SQLAlchemy 2.0 + asyncpg.
"""

from __future__ import annotations

import os
from typing import AsyncGenerator

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.constants import DATABASE_URL_DEFAULT, DATABASE_URL_ENV


class Base(DeclarativeBase):
    pass


DATABASE_URL: str = os.getenv(DATABASE_URL_ENV, DATABASE_URL_DEFAULT)

engine = create_async_engine(
    DATABASE_URL,
    pool_size=10,
    max_overflow=20,
    echo=False,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    expire_on_commit=False,
    class_=AsyncSession,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency — yields an async DB session."""
    async with AsyncSessionLocal() as session:
        yield session


async def create_tables() -> None:
    """Called once at startup to create tables if they do not exist."""
    from app.db import models as _models  # noqa: F401 — ensure models are registered
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(add_missing_columns)


# create_all() never alters existing tables, so columns added after a table was
# first created are listed here and added in place (nullable, so old rows stay valid).
_ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("audit_log", "escalation_status", "VARCHAR(30)"),
    ("audit_log", "config_applied", "VARCHAR(400)"),
    ("audit_log", "escalation_id", "VARCHAR(36)"),
    ("audit_log", "feedback_label", "VARCHAR(20)"),
    ("audit_log", "feedback_note", "TEXT"),
    ("audit_log", "feedback_by", "VARCHAR(255)"),
    ("audit_log", "feedback_at", "TIMESTAMP WITH TIME ZONE"),
]


def add_missing_columns(sync_conn) -> None:
    inspector = inspect(sync_conn)
    for table, column, ddl_type in _ADDED_COLUMNS:
        if not inspector.has_table(table):
            continue
        if column not in {c["name"] for c in inspector.get_columns(table)}:
            sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
