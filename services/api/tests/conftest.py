"""Shared pytest fixtures for backend test isolation.

Redirects filesystem upload, model registry, experiment tracking, deployment,
monitoring, activity feed, ownership, and workspace roots into pytest's
per-test ``tmp_path`` so running the test suite never mutates developer or
repository ``services/api/uploads/`` state, and guarantees FastAPI
``dependency_overrides`` are cleared after every test.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterator

import pytest


def _patch_if_imported_or_importable(
    monkeypatch: pytest.MonkeyPatch,
    module_path: str,
    attrs: dict[str, object],
) -> None:
    """Import ``module_path`` if available and patch each attribute via monkeypatch."""
    try:
        mod = sys.modules.get(module_path) or __import__(module_path, fromlist=["*"])
    except ImportError:
        return
    for name, value in attrs.items():
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, value)


@pytest.fixture(autouse=True)
def _isolate_test_storage_and_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Isolate filesystem side effects per test and reset FastAPI overrides."""
    uploads_root = tmp_path / "uploads"
    models_dir = uploads_root / "models"
    registry_dir = models_dir / "registry"
    lineage_dir = registry_dir / "lineage"
    experiments_dir = uploads_root / "experiments"
    deployments_dir = uploads_root / "deployments"
    v6a_dir = deployments_dir / "v6a"
    v6a_endpoints_dir = v6a_dir / "endpoints"
    predictions_dir = uploads_root / "predictions"
    prediction_logs_dir = uploads_root / "prediction_logs"
    monitoring_dir = uploads_root / "monitoring"
    activity_dir = uploads_root / "activity"
    ownership_dir = uploads_root / "ownership"
    admin_dir = uploads_root / "admin"
    workspaces_dir = uploads_root / "workspaces"

    for directory in (uploads_root, models_dir, registry_dir, experiments_dir, workspaces_dir):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("STORAGE_BACKEND", "local")

    from app.config import settings

    monkeypatch.setattr(settings, "upload_dir", str(uploads_root))
    monkeypatch.setattr(settings, "storage_backend", "local")

    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ingestion.storage_backend",
        {"_CACHED_BACKEND": None},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.artifact_manager",
        {
            "_MODELS_DIR": str(models_dir),
            "_REGISTRY_DIR": str(registry_dir),
            "_EXPERIMENTS_DIR": str(experiments_dir),
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.model_registry",
        {
            "_REGISTRY_ROOT": str(registry_dir),
            "_INDEX_PATH": str(registry_dir / "index.json"),
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.model_version_manager",
        {
            "_REGISTRY_ROOT": str(registry_dir),
            "_FAMILIES_PATH": str(registry_dir / "version_families.json"),
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.model_lineage",
        {"_LINEAGE_ROOT": str(lineage_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.model_governance",
        {"_REGISTRY_ROOT": str(registry_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.experiment_tracker",
        {"_EXPERIMENTS_ROOT": str(experiments_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.deployment_manager",
        {
            "_DEPLOYMENTS_ROOT": str(deployments_dir),
            "_INDEX_PATH": str(deployments_dir / "index.json"),
            "_DEPLOYMENTS_CACHE": {},
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.deployment_registry",
        {
            "_V6A_ROOT": str(v6a_dir),
            "_INDEX_PATH": str(v6a_dir / "index.json"),
            "_ACTIVE_PATH": str(v6a_dir / "active.json"),
            "_ENDPOINTS_DIR": str(v6a_endpoints_dir),
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.endpoint_manager",
        {
            "_V6A_ROOT": str(v6a_dir),
            "_ENDPOINTS_DIR": str(v6a_endpoints_dir),
            "_ENDPOINTS_INDEX": str(v6a_endpoints_dir / "index.json"),
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.inference_engine",
        {"_PREDICTIONS_OUTPUT_DIR": str(predictions_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.prediction_logger",
        {
            "_LOGS_DIR": str(prediction_logs_dir),
            "_INDEX_PATH": str(prediction_logs_dir / "index.json"),
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.monitoring.monitoring_registry",
        {"_monitoring_root": lambda: str(monitoring_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.activity_feed",
        {"_activity_root": lambda: str(activity_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.ml.resource_ownership",
        {"_ownership_root": lambda: str(ownership_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.admin._storage",
        {
            "ADMIN_ROOT": str(admin_dir),
            "AUDIT_DIR": str(admin_dir / "audit"),
            "SECURITY_DIR": str(admin_dir / "security"),
            "BACKUP_DIR": str(admin_dir / "backups"),
            "NOTIFICATIONS_DIR": str(admin_dir / "notifications"),
            "FEATURE_FLAGS_DIR": str(admin_dir / "feature_flags"),
            "MAINTENANCE_DIR": str(admin_dir / "maintenance"),
            "OPERATIONS_DIR": str(admin_dir / "operations"),
        },
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "services.worker.core.dataset_loader",
        {"UPLOADS_DIR": str(uploads_root)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "services.worker.core.serialization",
        {"MODELS_DIR": str(models_dir)},
    )
    _patch_if_imported_or_importable(
        monkeypatch,
        "app.services.workspace_filesystem_service",
        {
            "UPLOADS_DIR": str(uploads_root),
            "WORKSPACES_ROOT": str(workspaces_dir),
        },
    )

    try:
        yield
    finally:
        # Clear any cached storage singleton created under tmp_path before teardown.
        storage_mod = sys.modules.get("app.ingestion.storage_backend")
        if storage_mod is not None and hasattr(storage_mod, "_CACHED_BACKEND"):
            setattr(storage_mod, "_CACHED_BACKEND", None)
        main_mod = sys.modules.get("app.main")
        app_obj = getattr(main_mod, "app", None) if main_mod is not None else None
        if app_obj is not None and hasattr(app_obj, "dependency_overrides"):
            app_obj.dependency_overrides.clear()
