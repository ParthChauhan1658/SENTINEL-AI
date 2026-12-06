"""
User accounts.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.security import PASSWORD_MIN_LENGTH, Role, hash_password
from app.db.models import User

logger = logging.getLogger(__name__)

ADMIN_EMAIL_ENV = "SENTINEL_ADMIN_EMAIL"
ADMIN_PASSWORD_ENV = "SENTINEL_ADMIN_PASSWORD"


class UserRepository:
    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._session_factory = session_factory

    async def count(self) -> int:
        async with self._session_factory() as session:
            return await session.scalar(select(func.count()).select_from(User)) or 0

    async def get(self, user_id: int) -> Optional[User]:
        async with self._session_factory() as session:
            return await session.get(User, user_id)

    async def get_by_email(self, email: str) -> Optional[User]:
        async with self._session_factory() as session:
            return await session.scalar(select(User).where(User.email == email.strip().lower()))

    async def list(self) -> list[User]:
        async with self._session_factory() as session:
            return list((await session.scalars(select(User).order_by(User.id))).all())

    async def create(self, email: str, password: str, role: Role, full_name: str) -> User:
        user = User(
            email=email.strip().lower(),
            full_name=full_name.strip(),
            password_hash=hash_password(password),
            role=role.value,
            is_active=True,
            created_at=datetime.now(timezone.utc),
        )
        async with self._session_factory() as session:
            session.add(user)
            await session.commit()
            await session.refresh(user)
        return user

    async def update(
        self,
        user_id: int,
        role: Optional[Role] = None,
        is_active: Optional[bool] = None,
        password: Optional[str] = None,
    ) -> Optional[User]:
        async with self._session_factory() as session:
            user = await session.get(User, user_id)
            if user is None:
                return None
            if role is not None:
                user.role = role.value
            if is_active is not None:
                user.is_active = is_active
            if password is not None:
                user.password_hash = hash_password(password)
            await session.commit()
            await session.refresh(user)
            return user


async def bootstrap_admin(repo: UserRepository) -> None:
    """Create the first Admin from the environment, only when no users exist."""
    if await repo.count() > 0:
        return
    email = os.getenv(ADMIN_EMAIL_ENV, "").strip()
    password = os.getenv(ADMIN_PASSWORD_ENV, "")
    if not email or not password:
        logger.warning(
            "No user accounts exist — set %s and %s to create the first Admin",
            ADMIN_EMAIL_ENV, ADMIN_PASSWORD_ENV,
        )
        return
    if len(password) < PASSWORD_MIN_LENGTH:
        logger.error(
            "%s must be at least %d characters — Admin not created",
            ADMIN_PASSWORD_ENV, PASSWORD_MIN_LENGTH,
        )
        return
    await repo.create(email, password, Role.ADMIN, "Administrator")
    logger.info("Initial Admin account created")
