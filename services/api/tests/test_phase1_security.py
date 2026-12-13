"""Phase 1 Security Regression Tests.

Covers core security primitives, RBAC least privilege, auth/OAuth/CSRF hardening,
deployment API key hashing, V6A/V6B tenant isolation, local deployment owner checks,
and classroom lab exam / violation / template isolation without requiring Postgres/Redis.
"""

from __future__ import annotations

import types
import uuid

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request
from starlette.testclient import TestClient

from app.core.permissions import Permission, has_permission
from app.core.security import (
    extract_role_value,
    get_trusted_client_ip,
    hash_api_key,
    is_tenant_record_visible,
    mask_api_key,
    resolve_safe_path,
    validate_outbound_url,
    validate_safe_id,
    verify_api_key,
)
from app.dependencies import get_current_active_user
from app.main import app
from app.models.local_deployment import LocalDeployment
from app.models.user import UserRole
from app.rbac.permission_engine import evaluate_owner_permission, evaluate_permission
from app.rbac.workspace_context import WorkspaceContext
from app.services.local_deployment_service import _assert_owner


def _make_user(
    *,
    role: UserRole = UserRole.member,
    org_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    is_suspended: bool = False,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=user_id or uuid.uuid4(),
        organisation_id=org_id or uuid.uuid4(),
        role=role,
        email="user@example.com",
        full_name="Test User",
        is_active=True,
        is_verified=True,
        is_suspended=is_suspended,
    )


def _make_deployment(
    *,
    name: str = "Model",
    owner_id: str | None = None,
) -> LocalDeployment:
    """Create a LocalDeployment instance for ownership assertions without DB I/O."""
    return LocalDeployment(
        job_id=f"job-{uuid.uuid4().hex[:8]}",
        model_id=f"model-{uuid.uuid4().hex[:8]}",
        name=name,
        owner_id=owner_id,
    )


def test_role_enum_and_security_primitives(tmp_path):
    # StrEnum serialization bug regression
    assert str(UserRole.member) == "member"
    assert extract_role_value(UserRole.faculty) == "faculty"
    assert extract_role_value(None) == ""

    # Path & identifier validation
    assert validate_safe_id("exp-123_v1.0", "experiment_id") == "exp-123_v1.0"
    for bad in ("", "..", "../secret", "a/b", "a\\b", "id\x00x", "id:colon"):
        with pytest.raises(HTTPException):
            validate_safe_id(bad, "test_id")

    resolved = resolve_safe_path(tmp_path, "sub", "item.json", create_base=True, raise_http=False)
    assert resolved == (tmp_path / "sub" / "item.json").resolve()
    for bad_path in ("../escape.json", "/etc/passwd", "C:\\Windows\\System32\\cmd.exe"):
        with pytest.raises(ValueError):
            resolve_safe_path(tmp_path, bad_path, raise_http=False)

    # Trusted proxy IP extraction
    untrusted_req = Request({
        "type": "http",
        "client": ("198.51.100.25", 5555),
        "headers": [(b"x-forwarded-for", b"1.2.3.4")],
    })
    assert get_trusted_client_ip(untrusted_req, ["10.0.0.0/8"]) == "198.51.100.25"

    proxied_req = Request({
        "type": "http",
        "client": ("10.1.2.3", 5555),
        "headers": [(b"x-forwarded-for", b"203.0.113.9, 10.9.8.7")],
    })
    assert get_trusted_client_ip(proxied_req, ["10.0.0.0/8"]) == "203.0.113.9"

    # SSRF validation
    assert validate_outbound_url("https://api.example.com/v1/", raise_http=False) == "https://api.example.com/v1"
    for bad_url in (
        "http://127.0.0.1:8000",
        "http://169.254.169.254/latest/meta-data",
        "http://user:pass@example.com",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_outbound_url(bad_url, allow_private=False, raise_http=False)
    assert validate_outbound_url("http://localhost:11434", allow_private=True, raise_http=False) == "http://localhost:11434"

    # Deployment API key hashing & masking
    raw_key = "ak_live_supersecret1234"
    stored_hash = hash_api_key(raw_key)
    assert stored_hash.startswith("sha256:")
    assert raw_key not in stored_hash
    assert verify_api_key(raw_key, stored_hash) is True
    assert verify_api_key("ak_live_wrong", stored_hash) is False
    assert mask_api_key(stored_hash) == "ak_live_********"
    assert mask_api_key(stored_hash, raw_key=raw_key) == raw_key


def test_rbac_least_privilege_and_local_owner_fail_closed():
    # Members cannot administer courses/classrooms/deployments
    assert has_permission(UserRole.member, Permission.COURSE_CREATE) is False
    assert has_permission(UserRole.member, Permission.CLASSROOM_CREATE) is False
    assert has_permission(UserRole.member, Permission.CLASSROOM_MANAGE) is False
    assert has_permission(UserRole.member, Permission.ASSIGNMENT_CREATE) is False
    assert has_permission(UserRole.member, Permission.SUBMISSION_EVALUATE) is False
    assert has_permission(UserRole.member, Permission.MODEL_DEPLOY) is False
    assert has_permission(UserRole.member, Permission.PORTFOLIO_PUBLISH) is False

    # Suspended user denied even if platform_owner or resource owner
    uid = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())
    suspended_ctx = WorkspaceContext(
        user_id=uid,
        organisation_id=org_id,
        workspace_id=ws_id,
        user_role="WORKSPACE_ADMIN",
        is_platform_owner=True,
        is_org_admin=True,
        user_suspended=True,
    )
    assert evaluate_permission(suspended_ctx, "datasets:read") is False
    assert evaluate_owner_permission(suspended_ctx, "datasets:delete", uid) is False

    # Org admin is still bounded by ORG_ADMIN permission set in evaluate_owner_permission
    org_admin_ctx = WorkspaceContext(
        user_id=uid,
        organisation_id=org_id,
        workspace_id=ws_id,
        user_role="ORG_ADMIN",
        is_platform_owner=False,
        is_org_admin=True,
        user_suspended=False,
    )
    assert evaluate_owner_permission(org_admin_ctx, "nonexistent:permission", "other-user") is False

    # Cross-org visibility fail-closed (including legacy unscoped system records)
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    user_a = _make_user(role=UserRole.faculty, org_id=org_a)
    user_b = _make_user(role=UserRole.org_admin, org_id=org_b)
    assert is_tenant_record_visible({"organisation_id": str(org_a)}, user_a) is True
    assert is_tenant_record_visible({"organisation_id": str(org_a)}, user_b) is False
    assert is_tenant_record_visible({"created_by": "system"}, user_b) is False

    # Local deployment _assert_owner: no Lab Slot or guest-student bypass
    dep_lab = _make_deployment(name="Lab Slot: Exam 1", owner_id=str(user_a.id))
    with pytest.raises(HTTPException) as exc:
        _assert_owner(dep_lab, str(user_b.id))
    assert exc.value.status_code == 403

    dep_guest = _make_deployment(name="Model", owner_id="guest-student")
    with pytest.raises(HTTPException):
        _assert_owner(dep_guest, "guest-student")

    dep_none = _make_deployment(name="Model", owner_id=None)
    with pytest.raises(HTTPException):
        _assert_owner(dep_none, str(user_a.id))


@pytest.mark.asyncio
async def test_auth_query_token_oauth_direct_and_notifications_security(monkeypatch):
    from pydantic import SecretStr
    from app.config import settings

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Query-string ?token= must never authenticate
        resp_ws = await client.get("/api/v1/auth/me?token=forged.jwt.token")
        assert resp_ws.status_code == 401
        resp_ws2 = await client.get("/api/v1/workspaces/?token=forged.jwt.token")
        assert resp_ws2.status_code == 401

        # /auth/providers exposes google_client_id for GIS when google_client_id is configured
        monkeypatch.setattr(settings, "google_client_id", "test-gis-client.apps.googleusercontent.com")
        monkeypatch.setattr(settings, "google_client_secret", SecretStr(""))
        resp_prov = await client.get("/api/v1/auth/providers")
        assert resp_prov.status_code == 200
        assert resp_prov.json()["google"] is True
        assert resp_prov.json()["google_client_id"] == "test-gis-client.apps.googleusercontent.com"

        # Direct OAuth endpoint rejects missing provider token even with google_client_id configured
        resp_oauth_direct = await client.post(
            "/api/v1/auth/oauth/google",
            json={"provider": "google", "email": "victim@example.com"},
        )
        assert resp_oauth_direct.status_code == 401

        # OAuth callback login without state/code fails closed (400 or 501)
        resp_oauth = await client.post(
            "/api/v1/auth/oauth/google/callback",
            json={
                "code": "oauth_direct",
                "state": "invalid-state",
            },
        )
        assert resp_oauth.status_code in (400, 501)

        # Unauthenticated notification trigger blocked
        resp_notif = await client.post("/api/v1/notifications/send-demo", json={"title": "hi", "message": "x"})
        assert resp_notif.status_code == 401

        # Non-admin member cannot call /auth/revoke or /auth/blacklist/stats
        member = _make_user(role=UserRole.member)
        app.dependency_overrides[get_current_active_user] = lambda: member
        try:
            resp_revoke = await client.post("/api/v1/auth/revoke?raw_token=abc")
            assert resp_revoke.status_code == 403
            resp_stats = await client.get("/api/v1/auth/blacklist/stats")
            assert resp_stats.status_code == 403
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

    # Unauthenticated WebSocket connections rejected before accept
    with TestClient(app) as tc:
        with pytest.raises(Exception):
            with tc.websocket_connect("/api/v1/notifications/ws"):
                pass
        with pytest.raises(Exception):
            with tc.websocket_connect("/api/v1/code/ws-lint"):
                pass


@pytest.mark.asyncio
async def test_v6a_v6b_auth_and_tenant_isolation(tmp_path, monkeypatch):
    import app.ml.deployment_registry as dreg
    import app.ml.endpoint_manager as epm
    import app.ml.monitoring.monitoring_registry as mreg

    v6a_root = tmp_path / "v6a"
    ep_root = v6a_root / "endpoints"
    mon_root = tmp_path / "monitoring"
    monkeypatch.setattr(dreg, "_V6A_ROOT", str(v6a_root))
    monkeypatch.setattr(dreg, "_INDEX_PATH", str(v6a_root / "index.json"))
    monkeypatch.setattr(dreg, "_ACTIVE_PATH", str(v6a_root / "active.json"))
    monkeypatch.setattr(dreg, "_ENDPOINTS_DIR", str(ep_root))
    monkeypatch.setattr(epm, "_ENDPOINTS_DIR", str(ep_root))
    monkeypatch.setattr(epm, "_ENDPOINTS_INDEX", str(ep_root / "index.json"))
    monkeypatch.setattr(mreg, "_monitoring_root", lambda: str(mon_root))

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    dev_a = _make_user(role=UserRole.faculty, org_id=org_a)
    dev_b = _make_user(role=UserRole.org_admin, org_id=org_b)
    learner_a = _make_user(role=UserRole.learner, org_id=org_a)

    # Pre-register a V6A deployment owned by Org A
    dep_id = "v6a-tenant-test-1"
    dreg.register_v6a_deployment({
        "deployment_id": dep_id,
        "deployment_name": "org-a-dep",
        "deployment_version": "v1.0.0",
        "deployment_state": "ACTIVE",
        "deployment_strategy": "BLUE_GREEN",
        "model_id": "model-a-1",
        "model_version": "v1",
        "model_family": "rf@ds",
        "endpoint_name": "org-a-ep",
        "created_by": str(dev_a.id),
        "owner_id": str(dev_a.id),
        "organisation_id": str(org_a),
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    })

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Unauthenticated V6A/V6B access rejected
            assert (await client.get("/api/v1/deployments/v6a")).status_code == 401
            assert (await client.get("/api/v1/deployments/v6a/monitoring/alerts")).status_code == 401

            # Learner cannot create deployment; non-admin cannot bypass policy with admin_override=True
            app.dependency_overrides[get_current_active_user] = lambda: learner_a
            resp_learner = await client.post(
                "/api/v1/deployments/v6a",
                json={"model_id": "m1", "deployment_name": "x", "deployment_strategy": "BLUE_GREEN"},
            )
            assert resp_learner.status_code == 403

            app.dependency_overrides[get_current_active_user] = lambda: dev_a
            resp_override = await client.post(
                "/api/v1/deployments/v6a",
                json={
                    "model_id": "m1",
                    "deployment_name": "x",
                    "deployment_strategy": "BLUE_GREEN",
                    "admin_override": True,
                },
            )
            assert resp_override.status_code == 403

            # Org B user (even org_admin) cannot view or list Org A's V6A deployment
            app.dependency_overrides[get_current_active_user] = lambda: dev_b
            assert (await client.get(f"/api/v1/deployments/v6a/{dep_id}")).status_code == 403
            list_b = await client.get("/api/v1/deployments/v6a")
            assert list_b.status_code == 200
            assert all(d["deployment_id"] != dep_id for d in list_b.json()["deployments"])

            # Org A user sees their own V6A deployment
            app.dependency_overrides[get_current_active_user] = lambda: dev_a
            assert (await client.get(f"/api/v1/deployments/v6a/{dep_id}")).status_code == 200
            list_a = await client.get("/api/v1/deployments/v6a")
            assert len(list_a.json()["deployments"]) == 1
    finally:
        app.dependency_overrides.pop(get_current_active_user, None)


@pytest.mark.asyncio
async def test_classrooms_lab_auth_and_session_isolation():
    from app.routers.classrooms import _STUDENT_LAB_SESSIONS, _resolve_dataset_filepath

    # Arbitrary host path read blocked in _resolve_dataset_filepath
    assert _resolve_dataset_filepath("/etc/passwd") is None
    assert _resolve_dataset_filepath("..\\..\\..\\Windows\\win.ini") is None

    org_a = uuid.uuid4()
    student_a = _make_user(role=UserRole.learner, org_id=org_a)
    student_b = _make_user(role=UserRole.learner, org_id=org_a)
    exam_id = f"exam-iso-{uuid.uuid4().hex[:6]}"
    session_key_a = f"{student_a.id}:{exam_id}"
    _STUDENT_LAB_SESSIONS[session_key_a] = {
        "exam_id": exam_id,
        "student_id": str(student_a.id),
        "organisation_id": str(org_a),
        "active_deployment_id": "lab-slot-secret-a",
        "deployment": {"deployment_id": "lab-slot-secret-a", "model_id": "m-a", "status": "RUNNING"},
        "status": "SUBMITTED",
        "is_locked": True,
    }

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Unauthenticated classroom lab & violation routes rejected
            assert (await client.get("/api/v1/classrooms/exams")).status_code == 401
            assert (await client.get("/api/v1/classrooms/violations/recent")).status_code == 401
            assert (await client.get("/api/v1/classrooms/templates")).status_code == 401

            # Student role cannot read instructor proctor violations
            app.dependency_overrides[get_current_active_user] = lambda: student_b
            assert (await client.get("/api/v1/classrooms/violations/recent")).status_code == 403
            assert (await client.get(f"/api/v1/classrooms/exams/{exam_id}/violations")).status_code == 403

            # Student B cannot view Student A's lab slot deployment (even with X-User-Id spoof header)
            resp_dep_b = await client.get(
                f"/api/v1/classrooms/exams/{exam_id}/deployment",
                headers={"X-User-Id": str(student_a.id)},
            )
            assert resp_dep_b.status_code == 404

            # Student B resetting session never unlocks Student A's submitted exam
            resp_reset = await client.post(f"/api/v1/classrooms/exams/{exam_id}/reset")
            assert resp_reset.status_code == 200
            assert _STUDENT_LAB_SESSIONS[session_key_a]["status"] == "SUBMITTED"
            assert _STUDENT_LAB_SESSIONS[session_key_a]["is_locked"] is True

            # Student A cannot self-reset after SUBMIT lock
            app.dependency_overrides[get_current_active_user] = lambda: student_a
            resp_reset_a = await client.post(f"/api/v1/classrooms/exams/{exam_id}/reset")
            assert resp_reset_a.status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_active_user, None)
        _STUDENT_LAB_SESSIONS.pop(session_key_a, None)
        _STUDENT_LAB_SESSIONS.pop(f"{student_b.id}:{exam_id}", None)
