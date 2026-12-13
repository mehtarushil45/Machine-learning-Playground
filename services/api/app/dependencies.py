"""FastAPI dependency providers.

Token resolution order
----------------------
``get_current_user`` resolves the Bearer token from two sources, in order:

  1. ``access_token`` httpOnly cookie — set by ``POST /auth/login``.
     Browser clients use this path automatically.

  2. ``Authorization: Bearer <token>`` header — for non-browser clients
     (CLI tools, mobile apps, integration tests).

If neither source provides a token, FastAPI returns 401 via the OAuth2 scheme.

Blacklist check
---------------
After token verification, two Redis checks are performed:

  1. Per-token blacklist check (``jti`` key) — was this token explicitly revoked?
  2. Per-user version check (``ver`` claim) — was a bulk-revocation issued?

Both checks fail-open (Redis downtime does not block login).
"""

from __future__ import annotations

import uuid
from typing import Annotated, AsyncGenerator

import jwt
from fastapi import Cookie, Depends, HTTPException, WebSocket, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.blacklist import get_user_token_version, is_token_blacklisted
from app.auth.jwt import decode_access_token
from app.core.security import extract_role_value
from app.database import AsyncSessionLocal
from app.models.user import User


# ── Database session ───────────────────────────────────────────────────────────

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session per request."""
    async with AsyncSessionLocal() as session:
        yield session


DBSession = Annotated[AsyncSession, Depends(get_db)]


# ── Token extraction — cookie-first, header fallback ──────────────────────────

# The OAuth2PasswordBearer scheme is kept as a fallback for non-browser clients
# and for the OpenAPI docs UI.  auto_error=False means FastAPI won't 401 when
# the header is absent — we handle that ourselves below after checking the cookie.
_bearer_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


async def _resolve_token(
    bearer_token: Annotated[str | None, Depends(_bearer_scheme)] = None,
    access_token_cookie: Annotated[str | None, Cookie(alias="access_token")] = None,
) -> str:
    """Extract the raw JWT from cookie (priority) or Authorization header.

    Cookie wins because it is httpOnly and therefore XSS-safe.
    The Authorization header is kept for non-browser clients.
    """
    raw = access_token_cookie or bearer_token
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return raw


# ── Current user (with blacklist check) ───────────────────────────────────────

async def _resolve_user_from_token(raw_token: str, db: AsyncSession) -> tuple[User | None, str]:
    """Decode JWT, verify Redis blacklist/token version, and load User.

    Returns ``(user, failure_reason)`` where failure_reason is ``""`` on success,
    ``"revoked"`` if explicitly revoked/stale, or ``"invalid"`` otherwise.
    """
    try:
        payload = decode_access_token(raw_token)
        user_id_str: str | None = payload.get("sub")
        if user_id_str is None:
            return None, "invalid"
        user_id = uuid.UUID(user_id_str)
    except (jwt.InvalidTokenError, ValueError):
        return None, "invalid"

    if await is_token_blacklisted(raw_token):
        return None, "revoked"

    token_ver: int = payload.get("ver", 0)
    current_ver = await get_user_token_version(str(user_id))
    if token_ver < current_ver:
        return None, "revoked"

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        return None, "invalid"
    return user, ""


async def get_current_user(
    raw_token: Annotated[str, Depends(_resolve_token)],
    db: DBSession,
) -> User:
    """Decode the token, check the blacklist, and return the User.

    Raises HTTP 401 if:
      - The token signature is invalid or expired.
      - The token's ``jti`` appears in the Redis blacklist (explicitly revoked).
      - The token's ``ver`` claim is behind the user's current token version.
      - No user record matches the ``sub`` claim.
    """
    user, reason = await _resolve_user_from_token(raw_token, db)
    if user is None:
        detail = "Token has been revoked" if reason == "revoked" else "Could not validate credentials"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_active_user(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Like ``get_current_user`` but also checks ``is_active`` and ``is_verified`` (Part D3)."""
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user",
        )
    if not getattr(current_user, "is_verified", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email is not verified. Please verify your email before accessing platform resources.",
            headers={"X-Error-Code": "EMAIL_NOT_VERIFIED"},
        )
    return current_user



CurrentUser = Annotated[User, Depends(get_current_active_user)]


async def get_current_user_optional(
    db: DBSession,
    bearer_token: Annotated[str | None, Depends(_bearer_scheme)] = None,
    access_token_cookie: Annotated[str | None, Cookie(alias="access_token")] = None,
) -> User | None:
    """Resolve current user if authentication token is present and valid; otherwise None."""
    raw = access_token_cookie or bearer_token
    if not raw:
        return None
    try:
        user, _ = await _resolve_user_from_token(raw, db)
        if user and user.is_active and getattr(user, "is_verified", True):
            return user
        return None
    except Exception:
        return None


async def get_websocket_user(websocket: WebSocket) -> User | None:
    """Authenticate a WebSocket connection using the access_token cookie or Bearer header."""
    raw_token = websocket.cookies.get("access_token")
    if not raw_token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            raw_token = auth_header[7:].strip() or None
    if not raw_token:
        return None
    try:
        async with AsyncSessionLocal() as db:
            user, _ = await _resolve_user_from_token(raw_token, db)
            if user and user.is_active and getattr(user, "is_verified", True):
                return user
    except Exception:
        return None
    return None


OptionalCurrentUser = Annotated[User | None, Depends(get_current_user_optional)]


# ── Admin-only gate ───────────────────────────────────────────────────────────

_ADMIN_ROLES: frozenset[str] = frozenset({
    "admin",
    "org_admin",
    "platform_admin",
    "platform_owner",
})


async def get_admin_user(
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> User:
    """Verify the current user holds an administrative role.

    Raises HTTP 403 (Forbidden) for any non-admin role, so that even
    authenticated regular/learner/member users cannot reach admin routes.
    """
    if extract_role_value(current_user.role) not in _ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator access required.",
        )
    return current_user


AdminUser = Annotated[User, Depends(get_admin_user)]
