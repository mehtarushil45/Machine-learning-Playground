"""Workspace context resolution — FastAPI dependency.

Resolves the effective workspace context for every request by reading
(in priority order):
  1. Header: ``X-Workspace-ID``
  2. Query param: ``workspace_id``
  3. JWT claim ``wid`` (V7A+ tokens)
  4. Default: the authenticated user's default workspace

The resolved context is a pure dataclass — no ORM objects escape this module.

Backward compatibility guarantee:
    All pre-V7A requests that don't provide any workspace signal are served
    via the user's default workspace. If no default workspace exists, the
    context is returned with ``workspace_id=None`` (for optional contexts).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

import jwt as _jwt
from fastapi import Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.blacklist import get_user_token_version, is_token_blacklisted
from app.auth.oauth2 import oauth2_scheme
from app.auth.jwt import decode_access_token
from app.core.security import extract_role_value
from app.dependencies import get_db
from app.models.user import User
from app.rbac.roles import PlatformRole

logger = logging.getLogger("apex_ml.workspace_context")


@dataclass(frozen=True)
class WorkspaceContext:
    """Immutable resolved context for a single request.

    Attributes:
        user_id: String UUID of the authenticated user.
        organisation_id: String UUID of the user's organisation.
        workspace_id: String UUID of the resolved workspace (may be None for
            optional contexts or when no default workspace exists).
        user_role: Effective WorkspaceRole string within this workspace
            (e.g. ``"ML_ENGINEER"``). None if user has no workspace membership.
        is_platform_owner: True if the user is a PLATFORM_OWNER.
        is_org_admin: True if the user is an ORG_ADMIN in this organisation.
        user_suspended: True if the user account is suspended.
        display_name: Human-readable name for activity feed events.
        correlation_id: Optional request-level correlation UUID for tracing.
    """

    user_id: str
    organisation_id: str
    workspace_id: Optional[str] = None
    user_role: Optional[str] = None
    is_platform_owner: bool = False
    is_org_admin: bool = False
    user_suspended: bool = False
    display_name: str = ""
    correlation_id: Optional[str] = None

    def to_dict(self) -> dict:
        """Serialise to a plain dict (for logging / response headers)."""
        return {
            "user_id": self.user_id,
            "organisation_id": self.organisation_id,
            "workspace_id": self.workspace_id,
            "user_role": self.user_role,
            "is_platform_owner": self.is_platform_owner,
            "is_org_admin": self.is_org_admin,
        }


# ── Internal helper ───────────────────────────────────────────────────────────

async def _resolve_workspace_role(
    user_id: str,
    workspace_id: str,
    db: AsyncSession,
) -> Optional[str]:
    """Return the workspace role string for *user_id* in *workspace_id*, or None."""
    try:
        from app.models.workspace_member import WorkspaceMember, MemberStatus  # lazy import

        import uuid
        result = await db.execute(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == uuid.UUID(workspace_id),
                WorkspaceMember.user_id == uuid.UUID(user_id),
                WorkspaceMember.status == MemberStatus.ACTIVE,
            )
        )
        member = result.scalar_one_or_none()
        return member.role.value if member else None
    except Exception as exc:
        logger.debug("workspace role resolution error: %s", exc)
        return None


async def _get_default_workspace_id(
    user_id: str,
    organisation_id: str,
    db: AsyncSession,
) -> Optional[str]:
    """Return the default workspace ID for this user's org, or None."""
    try:
        from app.models.workspace import Workspace, WorkspaceStatus  # lazy import
        import uuid

        result = await db.execute(
            select(Workspace).where(
                Workspace.organisation_id == uuid.UUID(organisation_id),
                Workspace.is_default == True,  # noqa: E712
                Workspace.status == WorkspaceStatus.ACTIVE,
            )
        )
        workspace = result.scalar_one_or_none()
        return str(workspace.id) if workspace else None
    except Exception as exc:
        logger.debug("default workspace lookup error: %s", exc)
        return None


# ── Core resolution logic ─────────────────────────────────────────────────────

async def _build_context(
    token: str,
    workspace_id_hint: Optional[str],
    db: AsyncSession,
    request: Optional[Request] = None,
) -> WorkspaceContext:
    """Build a WorkspaceContext from a JWT token + optional workspace hint."""
    import uuid

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    revoked_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Token has been revoked",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # 1. Decode JWT and validate UUID claims
    try:
        payload = decode_access_token(token)
        user_id_str: str | None = payload.get("sub")
        org_id_claim: str | None = payload.get("org")
        jwt_workspace_id: str | None = payload.get("wid")  # V7A+ optional claim
        if not user_id_str or not org_id_claim:
            raise credentials_exception
        user_uuid = uuid.UUID(user_id_str)
    except (_jwt.InvalidTokenError, ValueError):
        raise credentials_exception

    # 2. Enforce Redis token blacklist and per-user bulk revocation version
    if await is_token_blacklisted(token):
        raise revoked_exception

    token_ver: int = payload.get("ver", 0)
    current_ver = await get_user_token_version(str(user_uuid))
    if token_ver < current_ver:
        raise revoked_exception

    # 3. Load user from DB and enforce verified / tenant binding
    result = await db.execute(select(User).where(User.id == user_uuid))
    user = result.scalar_one_or_none()
    if user is None:
        raise credentials_exception

    effective_org_id = str(user.organisation_id)
    if str(org_id_claim) != effective_org_id:
        raise credentials_exception

    if not getattr(user, "is_verified", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email is not verified. Please verify your email before accessing platform resources.",
            headers={"X-Error-Code": "EMAIL_NOT_VERIFIED"},
        )

    # 4. Determine platform-level role using Enum.value safely
    platform_role_val = extract_role_value(getattr(user, "role", None)).lower()
    is_owner = platform_role_val in (PlatformRole.PLATFORM_OWNER.value, "platform_admin")
    is_admin = platform_role_val in (PlatformRole.ORG_ADMIN.value, "org_admin", "admin")
    is_suspended = not getattr(user, "is_active", True)

    # 5. Resolve workspace (priority: header/param > JWT claim > default)
    #    and enforce strict organisation containment.
    from app.models.workspace import Workspace  # lazy import

    workspace_id: Optional[str] = None
    explicit_hint = workspace_id_hint.strip() if isinstance(workspace_id_hint, str) and workspace_id_hint.strip() else None
    candidate_ws_id = explicit_hint or jwt_workspace_id

    if candidate_ws_id:
        try:
            ws_uuid = uuid.UUID(candidate_ws_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid workspace identifier.",
            )
        ws_res = await db.execute(select(Workspace).where(Workspace.id == ws_uuid))
        ws_obj = ws_res.scalar_one_or_none()
        if ws_obj is None:
            if explicit_hint:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Workspace not found.",
                )
            workspace_id = await _get_default_workspace_id(str(user_uuid), effective_org_id, db)
        elif not is_owner and str(ws_obj.organisation_id) != effective_org_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: workspace belongs to a different organisation.",
            )
        else:
            workspace_id = str(ws_obj.id)
    else:
        workspace_id = await _get_default_workspace_id(str(user_uuid), effective_org_id, db)

    # 6. Resolve workspace role (only after tenant verification succeeded)
    workspace_role: Optional[str] = None
    if workspace_id:
        workspace_role = await _resolve_workspace_role(str(user_uuid), workspace_id, db)
        # Org admins (within own org) and platform owners get workspace admin fallback
        if workspace_role is None and (is_owner or is_admin):
            workspace_role = "WORKSPACE_ADMIN"

    # 7. Extract correlation_id from request headers (set by client or gateway)
    correlation_id: Optional[str] = None
    if request:
        correlation_id = request.headers.get("X-Correlation-ID")

    display_name = getattr(user, "full_name", None) or getattr(user, "email", str(user_uuid))

    return WorkspaceContext(
        user_id=str(user_uuid),
        organisation_id=effective_org_id,
        workspace_id=workspace_id,
        user_role=workspace_role,
        is_platform_owner=is_owner,
        is_org_admin=is_admin,
        user_suspended=is_suspended,
        display_name=str(display_name),
        correlation_id=correlation_id,
    )


def _extract_request_token(request: Request, bearer_token: Optional[str]) -> Optional[str]:
    """Resolve JWT from httpOnly cookie first, then Authorization Bearer header."""
    return request.cookies.get("access_token") or bearer_token or None


# ── FastAPI dependencies ──────────────────────────────────────────────────────

async def get_workspace_context(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    x_workspace_id: Optional[str] = Header(None, alias="X-Workspace-ID"),
    workspace_id_query: Optional[str] = Query(None, alias="workspace_id"),
    db: AsyncSession = Depends(get_db),
) -> WorkspaceContext:
    """Resolve and return the fully-authenticated workspace context.

    This is the primary authentication/authorisation dependency for all V7A
    endpoints.  Raises HTTP 401 on invalid tokens, HTTP 403 on suspension.

    The workspace is resolved from (in order):
    ``X-Workspace-ID`` header → ``workspace_id`` query param → JWT ``wid`` claim
    → user's default workspace.
    """
    raw_token = _extract_request_token(request, token)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    workspace_hint = x_workspace_id or workspace_id_query
    ctx = await _build_context(raw_token, workspace_hint, db, request)

    if ctx.user_suspended:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is suspended.",
        )
    return ctx


async def get_optional_workspace_context(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    x_workspace_id: Optional[str] = Header(None, alias="X-Workspace-ID"),
    workspace_id_query: Optional[str] = Query(None, alias="workspace_id"),
    db: AsyncSession = Depends(get_db),
) -> Optional[WorkspaceContext]:
    """Like ``get_workspace_context`` but returns None instead of raising on
    missing/invalid tokens.

    Used on V1–V6B endpoints where workspace context is advisory (backward compat).
    """
    raw_token = _extract_request_token(request, token)
    if not raw_token:
        return None
    try:
        workspace_hint = x_workspace_id or workspace_id_query
        ctx = await _build_context(raw_token, workspace_hint, db, request)
        return None if ctx.user_suspended else ctx
    except HTTPException:
        return None
    except Exception as exc:
        logger.debug("optional context resolution failed: %s", exc)
        return None
