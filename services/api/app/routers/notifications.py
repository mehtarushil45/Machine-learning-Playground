"""Notifications Router & WebSocket Endpoint."""

from __future__ import annotations

from typing import Optional
from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect, status

from app.core.security import extract_role_value
from app.dependencies import _ADMIN_ROLES, CurrentUser, get_websocket_user
from app.schemas.notification import MarkReadResponse, NotificationListResponse, NotificationSchema
from app.websocket.notification_manager import (
    create_notification,
    get_user_notifications,
    notification_manager,
)

router = APIRouter(prefix="/notifications", tags=["Notifications"])


@router.get("", response_model=NotificationListResponse, summary="List user notifications")
async def list_notifications(current_user: CurrentUser) -> NotificationListResponse:
    """Retrieve all notifications for the authenticated user."""
    user_id = str(current_user.id)
    notifs = get_user_notifications(user_id)
    unread_count = sum(1 for n in notifs if not n.get("is_read", False))
    return NotificationListResponse(
        unread_count=unread_count,
        notifications=[NotificationSchema(**n) for n in notifs],
    )


@router.patch("/{notification_id}/read", response_model=MarkReadResponse, summary="Mark notification as read")
async def mark_notification_read(
    notification_id: str,
    current_user: CurrentUser,
) -> MarkReadResponse:
    """Mark a specific notification as read by ID."""
    user_id = str(current_user.id)
    notifs = get_user_notifications(user_id)
    found = False
    for n in notifs:
        if n["id"] == notification_id:
            n["is_read"] = True
            found = True
            break

    if not found:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Notification '{notification_id}' not found.",
        )

    unread_count = sum(1 for n in notifs if not n.get("is_read", False))
    return MarkReadResponse(message="Notification marked as read", unread_count=unread_count)


@router.post("/mark-all-read", response_model=MarkReadResponse, summary="Mark all notifications as read")
async def mark_all_notifications_read(current_user: CurrentUser) -> MarkReadResponse:
    """Mark all notifications as read for current user."""
    user_id = str(current_user.id)
    notifs = get_user_notifications(user_id)
    for n in notifs:
        n["is_read"] = True

    return MarkReadResponse(message="All notifications marked as read", unread_count=0)


@router.post("/send-demo", summary="Trigger a demo notification")
async def trigger_demo_notification(
    current_user: CurrentUser,
    title: str = Query("Job Completed", description="Notification title"),
    message: str = Query("RandomForest model training completed with 94.2% accuracy.", description="Message body"),
    type_val: str = Query("success", description="info, success, warning, error"),
    user_id: Optional[str] = Query(None, description="Target user ID (admin only)"),
) -> dict:
    """Send a real-time notification via WebSocket to the authenticated user."""
    allowed_types = {"info", "success", "warning", "error"}
    safe_type = type_val if type_val in allowed_types else "info"
    target_user_id = str(current_user.id)

    if user_id and user_id != target_user_id:
        if extract_role_value(current_user.role) not in _ADMIN_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot dispatch notifications to another user.",
            )
        target_user_id = user_id

    notif = create_notification(
        user_id=target_user_id,
        title=title[:140],
        message=message[:1000],
        type_val=safe_type,
        link="/models/training",
    )
    await notification_manager.send_personal_notification(target_user_id, notif)
    return {"message": "Notification dispatched", "notification": notif}


@router.websocket("/ws")
async def notifications_websocket(websocket: WebSocket):
    """Authenticated WebSocket endpoint for real-time notification streaming."""
    user = await get_websocket_user(websocket)
    if user is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    user_id = str(user.id)
    await notification_manager.connect(websocket, user_id)
    try:
        # Send initial ping/connection confirmation frame
        await websocket.send_json({
            "event": "CONNECTED",
            "message": f"Real-time notifications connected for user '{user_id}'.",
        })
        while True:
            # Keep connection alive and listen for ping/pong
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        notification_manager.disconnect(websocket, user_id)
    except Exception:
        notification_manager.disconnect(websocket, user_id)
