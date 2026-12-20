"""
Authentication primitives: password hashing, JWTs, roles and the permission matrix.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Optional

import jwt

logger = logging.getLogger(__name__)

JWT_SECRET_ENV = "JWT_SECRET"
JWT_EXPIRE_ENV = "JWT_EXPIRE_MINUTES"
INGEST_API_KEY_ENV = "INGEST_API_KEY"
CORS_ORIGINS_ENV = "CORS_ALLOWED_ORIGINS"

JWT_ALGORITHM = "HS256"
JWT_DEFAULT_EXPIRE_MINUTES = 480           # one shift
JWT_MIN_SECRET_LENGTH = 32
DEFAULT_CORS_ORIGINS = ["http://localhost:3000", "http://127.0.0.1:3000"]
PASSWORD_MIN_LENGTH = 12


class Role(str, Enum):
    ADMIN = "Admin"
    DOCTOR = "Doctor"
    NURSE = "Nurse"
    TECHNICIAN = "Technician"


class Permission(str, Enum):
    VITALS_READ = "vitals:read"
    FACILITIES_READ = "facilities:read"
    AUDIT_READ = "audit:read"
    FALL_ACKNOWLEDGE = "fall:acknowledge"
    APPOINTMENT_BOOK = "appointment:book"
    CONTACTS_READ = "contacts:read"
    CONTACTS_WRITE = "contacts:write"
    DEVICE_REGISTER = "device:register"
    NOTIFICATION_TEST = "notification:test"
    SIMULATOR_READ = "simulator:read"
    SIMULATOR_CONTROL = "simulator:control"
    VITALS_INGEST = "vitals:ingest"
    CONFIG_MANAGE = "config:manage"
    USERS_MANAGE = "users:manage"
    FEEDBACK_WRITE = "feedback:write"
    FEEDBACK_READ = "feedback:read"
    AUDIT_EXPORT = "audit:export"
    METRICS_READ = "metrics:read"
    SYSTEM_READ = "system:read"


_ALL = frozenset(Role)
_CLINICAL = frozenset({Role.ADMIN, Role.DOCTOR, Role.NURSE})
_OPERATIONS = frozenset({Role.ADMIN, Role.TECHNICIAN})

# Technicians run the system but get no access to patient data (minimum necessary).
PERMISSIONS: dict[Permission, frozenset[Role]] = {
    Permission.VITALS_READ:       _CLINICAL,
    Permission.FACILITIES_READ:   _CLINICAL,       # uses patient location
    Permission.AUDIT_READ:        _CLINICAL,
    Permission.FALL_ACKNOWLEDGE:  _CLINICAL,       # cancels an EMS countdown
    Permission.APPOINTMENT_BOOK:  _CLINICAL,
    Permission.CONTACTS_READ:     _ALL,
    Permission.CONTACTS_WRITE:    frozenset({Role.ADMIN, Role.DOCTOR}),
    Permission.DEVICE_REGISTER:   _ALL,
    Permission.NOTIFICATION_TEST: _OPERATIONS,     # sends to arbitrary recipients
    Permission.SIMULATOR_READ:    _ALL,
    Permission.SIMULATOR_CONTROL: _OPERATIONS,     # injects synthetic readings
    Permission.VITALS_INGEST:     _OPERATIONS,     # devices use the ingest API key
    Permission.CONFIG_MANAGE:     frozenset({Role.ADMIN}),
    Permission.USERS_MANAGE:      frozenset({Role.ADMIN}),
    # Judging whether an alert was right is a clinical call, so Admins cannot do it.
    Permission.FEEDBACK_WRITE:    frozenset({Role.DOCTOR, Role.NURSE}),
    Permission.FEEDBACK_READ:     _CLINICAL,       # aggregates are built from patient records
    Permission.AUDIT_EXPORT:      frozenset({Role.ADMIN}),
    Permission.METRICS_READ:      _OPERATIONS,     # Prometheus text; scrapers may use METRICS_TOKEN
    Permission.SYSTEM_READ:       _ALL,            # aggregate counters only, no patient data
}


# ── Passwords (scrypt, standard library) ──────────────────────────────────────

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt${}${}".format(
        base64.b64encode(salt).decode(), base64.b64encode(digest).decode()
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), **_SCRYPT)
        return hmac.compare_digest(actual, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


# ── Tokens ────────────────────────────────────────────────────────────────────

_ephemeral_secret: Optional[str] = None


def jwt_secret() -> str:
    """The configured signing secret, or a random per-process one if unset."""
    configured = os.getenv(JWT_SECRET_ENV, "").strip()
    if configured:
        if len(configured) < JWT_MIN_SECRET_LENGTH:
            raise RuntimeError(
                f"{JWT_SECRET_ENV} must be at least {JWT_MIN_SECRET_LENGTH} characters"
            )
        return configured
    global _ephemeral_secret
    if _ephemeral_secret is None:
        _ephemeral_secret = secrets.token_urlsafe(48)
        logger.warning(
            "%s is not set — using a temporary secret; all logins expire on restart",
            JWT_SECRET_ENV,
        )
    return _ephemeral_secret


def token_lifetime_minutes() -> int:
    try:
        return max(1, int(os.getenv(JWT_EXPIRE_ENV) or JWT_DEFAULT_EXPIRE_MINUTES))
    except ValueError:
        return JWT_DEFAULT_EXPIRE_MINUTES


def create_access_token(user_id: int, role: str, expires_minutes: Optional[int] = None) -> str:
    now = datetime.now(timezone.utc)
    minutes = token_lifetime_minutes() if expires_minutes is None else expires_minutes
    return jwt.encode(
        {"sub": str(user_id), "role": role, "iat": now, "exp": now + timedelta(minutes=minutes)},
        jwt_secret(),
        algorithm=JWT_ALGORITHM,
    )


def decode_access_token(token: str) -> dict:
    """Raises jwt.PyJWTError if the token is invalid or expired."""
    return jwt.decode(
        token, jwt_secret(), algorithms=[JWT_ALGORITHM], options={"require": ["sub", "exp"]}
    )


def ingest_key_matches(candidate: Optional[str]) -> bool:
    expected = os.getenv(INGEST_API_KEY_ENV, "").strip()
    return bool(expected and candidate) and hmac.compare_digest(
        candidate.encode(), expected.encode()
    )


# ── CORS ──────────────────────────────────────────────────────────────────────

def cors_allowed_origins() -> list[str]:
    raw = os.getenv(CORS_ORIGINS_ENV, "").strip()
    if not raw:
        return list(DEFAULT_CORS_ORIGINS)
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    if "*" in origins:
        logger.error("%s: wildcard '*' is not allowed and was ignored", CORS_ORIGINS_ENV)
        origins = [o for o in origins if o != "*"]
    return origins
