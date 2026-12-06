"""
Authentication and user management.

POST  /api/v1/auth/login          — email + password → JWT
GET   /api/v1/auth/me             — current user
GET   /api/v1/auth/users          — Admin
POST  /api/v1/auth/users          — Admin
PATCH /api/v1/auth/users/{id}     — Admin (role, is_active, password)
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.auth import CurrentUser, get_current_user, require
from app.core.security import (
    PASSWORD_MIN_LENGTH,
    Permission,
    Role,
    create_access_token,
    hash_password,
    token_lifetime_minutes,
    verify_password,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# Verified against when the account does not exist, so timing does not reveal it.
_DUMMY_HASH = hash_password("not-a-real-password")


class LoginRequest(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=1024)


class CreateUserRequest(BaseModel):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=1024)
    role: Role
    full_name: str = Field(min_length=1, max_length=200)


class UpdateUserRequest(BaseModel):
    role: Optional[Role] = None
    is_active: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=PASSWORD_MIN_LENGTH, max_length=1024)


def _public(user) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.full_name,
        "role": user.role.value if isinstance(user.role, Role) else user.role,
        **({"is_active": user.is_active} if hasattr(user, "is_active") else {}),
    }


@router.post("/login")
async def login(request: Request, body: LoginRequest):
    try:
        user = await request.app.state.user_repo.get_by_email(body.email)
    except Exception as exc:
        logger.error("Login failed — user database unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="Authentication database unavailable")

    valid = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
    if not (user and valid and user.is_active):
        logger.warning("Failed login attempt")
        raise HTTPException(status_code=401, detail="Incorrect email or password")

    return {
        "access_token": create_access_token(user.id, user.role),
        "token_type": "bearer",
        "expires_in": token_lifetime_minutes() * 60,
        "user": _public(user),
    }


@router.get("/me")
async def me(user: CurrentUser = Depends(get_current_user)):
    return {"id": user.id, "email": user.email, "name": user.full_name, "role": user.role.value}


@router.get("/users", dependencies=[Depends(require(Permission.USERS_MANAGE))])
async def list_users(request: Request):
    return {"users": [_public(u) for u in await request.app.state.user_repo.list()]}


@router.post("/users", status_code=201, dependencies=[Depends(require(Permission.USERS_MANAGE))])
async def create_user(request: Request, body: CreateUserRequest):
    repo = request.app.state.user_repo
    if await repo.get_by_email(body.email):
        raise HTTPException(status_code=409, detail="A user with that email already exists")
    return _public(await repo.create(body.email, body.password, body.role, body.full_name))


@router.patch("/users/{user_id}")
async def update_user(
    user_id: int,
    request: Request,
    body: UpdateUserRequest,
    admin: CurrentUser = Depends(require(Permission.USERS_MANAGE)),
):
    # Guarantees at least one working Admin always remains.
    if user_id == admin.id and (body.is_active is False or body.role not in (None, Role.ADMIN)):
        raise HTTPException(status_code=400, detail="You cannot disable or demote your own account")
    user = await request.app.state.user_repo.update(
        user_id, role=body.role, is_active=body.is_active, password=body.password
    )
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    logger.info("User %d updated by admin %d", user_id, admin.id)
    return _public(user)
