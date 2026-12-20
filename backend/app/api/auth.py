"""
FastAPI authentication / authorisation dependencies.

Usage:  @router.get("/x", dependencies=[Depends(require(Permission.AUDIT_READ))])
"""

from __future__ import annotations

import hmac
import logging
import os
from dataclasses import dataclass
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request, WebSocket
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.security import (
    PERMISSIONS,
    Permission,
    Role,
    decode_access_token,
    ingest_key_matches,
)

logger = logging.getLogger(__name__)
_bearer = HTTPBearer(auto_error=False)
INGEST_KEY_HEADER = "x-ingest-key"


@dataclass(frozen=True)
class CurrentUser:
    id: int
    email: str
    full_name: str
    role: Role


def _unauthorised(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


async def user_from_token(app_state, token: str) -> CurrentUser:
    """
    Validate a token and load the account, so that deactivation and role changes
    take effect immediately rather than when the token expires.
    """
    try:
        user_id = int(decode_access_token(token)["sub"])
    except (jwt.PyJWTError, ValueError):
        raise _unauthorised("Invalid or expired token")
    try:
        user = await app_state.user_repo.get(user_id)
    except Exception as exc:
        logger.error("User lookup failed: %s", exc)
        raise HTTPException(status_code=503, detail="Authentication database unavailable")
    if user is None or not user.is_active:
        raise _unauthorised("Account is disabled or no longer exists")
    return CurrentUser(user.id, user.email, user.full_name, Role(user.role))


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> CurrentUser:
    if credentials is None:
        raise _unauthorised("Not authenticated")
    return await user_from_token(request.app.state, credentials.credentials)


def _check(user: CurrentUser, permission: Permission) -> CurrentUser:
    if user.role not in PERMISSIONS[permission]:
        raise HTTPException(
            status_code=403,
            detail=f"Role {user.role.value} is not allowed to perform {permission.value}",
        )
    return user


def require(permission: Permission):
    async def dependency(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        return _check(user, permission)

    return dependency


async def require_ingest(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> None:
    """Devices send X-Ingest-Key; people send a bearer token with ingest permission."""
    if ingest_key_matches(request.headers.get(INGEST_KEY_HEADER)):
        return
    _check(await get_current_user(request, credentials), Permission.VITALS_INGEST)


METRICS_TOKEN_ENV = "METRICS_TOKEN"
MIN_METRICS_TOKEN_LENGTH = 16


async def require_metrics(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> None:
    """
    A Prometheus scraper cannot log in, so a static bearer token (METRICS_TOKEN, 16+
    characters) is accepted. Otherwise the caller must be a user with metrics:read.
    """
    token = os.getenv(METRICS_TOKEN_ENV, "")
    if (
        credentials is not None
        and len(token) >= MIN_METRICS_TOKEN_LENGTH
        and hmac.compare_digest(credentials.credentials.encode(), token.encode())
    ):
        return
    _check(await get_current_user(request, credentials), Permission.METRICS_READ)


async def websocket_may_ingest(websocket: WebSocket) -> bool:
    if ingest_key_matches(websocket.headers.get(INGEST_KEY_HEADER)):
        return True
    scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    try:
        _check(await user_from_token(websocket.app.state, token), Permission.VITALS_INGEST)
    except HTTPException:
        return False
    return True
