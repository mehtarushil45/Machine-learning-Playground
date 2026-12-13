"""Users router — user profile, activity and directory API.

Prefix: /api/v1/users
"""

from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db
from app.rbac import require_permission, WorkspaceContext
from app.rbac.workspace_context import get_workspace_context

router = APIRouter(prefix="/users", tags=["Users"])

DBSession = Annotated[AsyncSession, Depends(get_db)]


@router.get("/me", summary="My profile", response_model=dict)
async def get_my_profile(
    db: DBSession,
    ctx: WorkspaceContext = Depends(get_workspace_context),
) -> dict:
    """Return the authenticated user's profile."""
    from app.ml.user_directory import get_user_profile

    profile = await get_user_profile(db, ctx.user_id)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    return {**profile, "workspace_context": ctx.to_dict()}


@router.patch("/me", summary="Update my profile", response_model=dict)
async def update_my_profile(
    patch: dict,
    db: DBSession,
    ctx: WorkspaceContext = Depends(get_workspace_context),
) -> dict:
    """Update the authenticated user's mutable profile fields."""
    from app.ml.user_directory import update_user_profile

    try:
        return await update_user_profile(db, ctx.user_id, patch)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/me/workspaces", summary="My workspace memberships", response_model=list)
async def get_my_workspaces(
    db: DBSession,
    ctx: WorkspaceContext = Depends(get_workspace_context),
) -> list:
    """Return all workspace memberships for the authenticated user."""
    from app.ml.user_directory import get_user_memberships

    return await get_user_memberships(db, ctx.user_id)


@router.get("/me/activity", summary="My activity", response_model=list)
async def get_my_activity(
    db: DBSession,
    ctx: WorkspaceContext = Depends(get_workspace_context),
    limit: int = Query(50, ge=1, le=200),
) -> list:
    """Return recent activity by the authenticated user."""
    from app.ml.user_directory import get_user_activity_summary

    summary = await get_user_activity_summary(
        db,
        ctx.user_id,
        ctx.organisation_id,
        ctx.workspace_id,
    )
    return summary.get("recent_events", [])[:limit]


async def _assert_same_org_user(
    db: AsyncSession,
    ctx: WorkspaceContext,
    target_user_id: str,
) -> dict:
    """Fetch user profile and verify tenant isolation against caller's org."""
    from app.ml.user_directory import get_user_profile as _get

    try:
        profile = await _get(db, target_user_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid user identifier.")
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    if not ctx.is_platform_owner and str(profile.get("organisation_id")) != ctx.organisation_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: cannot access or modify users in another organisation.",
        )
    return profile


@router.get("/{user_id}", summary="Get user profile", response_model=dict)
async def get_user_profile(
    user_id: str,
    db: DBSession,
    ctx: WorkspaceContext = require_permission("workspace:read"),
) -> dict:
    """Return a user's profile within the caller's organisation."""
    return await _assert_same_org_user(db, ctx, user_id)


@router.post("/{user_id}/suspend", summary="Suspend user", response_model=dict)
async def suspend_user(
    user_id: str,
    db: DBSession,
    ctx: WorkspaceContext = require_permission("org:manage"),
    reason: str = Query(""),
) -> dict:
    """Deactivate a user account (org admin within own organisation only)."""
    from app.ml.user_directory import suspend_user as _suspend

    await _assert_same_org_user(db, ctx, user_id)
    try:
        return await _suspend(db, user_id, ctx.user_id, reason=reason)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/{user_id}/restore", summary="Restore user", response_model=dict)
async def restore_user(
    user_id: str,
    db: DBSession,
    ctx: WorkspaceContext = require_permission("org:manage"),
) -> dict:
    """Reactivate a suspended user account (org admin within own organisation only)."""
    from app.ml.user_directory import restore_user as _restore

    await _assert_same_org_user(db, ctx, user_id)
    try:
        return await _restore(db, user_id, ctx.user_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
