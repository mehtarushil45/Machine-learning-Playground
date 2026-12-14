"""Tests for Phase 4 hardening: sandbox runner modes, live admin metrics, and archive backups."""

from __future__ import annotations

import io
import os
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


def test_sandbox_runner_container_args_and_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Container command must harden network, capabilities, FS, and fail closed when required."""
    from app.config import settings
    from app.core import sandbox_runner

    script = tmp_path / "train.py"
    script.write_text("print('ok')", encoding="utf-8")

    monkeypatch.setattr(sandbox_runner.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(settings, "code_execution_container_image", "ml-sandbox:latest")
    cmd, cwd = sandbox_runner.build_execution_command(
        str(tmp_path),
        str(script),
        mode="container",
        memory_limit_mb=512,
        env={"PYTHONUNBUFFERED": "1", "MLPG_SANDBOX": "1"},
    )
    assert cwd == str(tmp_path)
    assert "--network=none" in cmd
    assert "--read-only" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert "--pids-limit=64" in cmd
    assert "--memory=512m" in cmd
    assert cmd[-3:] == ["ml-sandbox:latest", "python3", "train.py"]

    monkeypatch.setattr(settings, "code_execution_isolation_mode", "container")
    monkeypatch.setattr(settings, "code_execution_require_container", True)
    monkeypatch.setattr(sandbox_runner, "is_docker_daemon_available", lambda timeout_seconds=1.5: False)
    with pytest.raises(RuntimeError, match="Docker daemon is unavailable"):
        sandbox_runner.resolve_sandbox_mode()

    monkeypatch.setattr(settings, "code_execution_isolation_mode", "auto")
    monkeypatch.setattr(settings, "code_execution_require_container", False)
    monkeypatch.setattr(settings, "app_env", "development")
    assert sandbox_runner.resolve_sandbox_mode() == "subprocess"


def test_admin_operations_reports_live_empty_state_without_placeholders(monkeypatch: pytest.MonkeyPatch):
    """Operations dashboard must return honest live worker/job counts instead of dummy workers."""
    from app.admin import operations_manager
    from app.services import code_execution_service

    monkeypatch.setattr(code_execution_service, "is_redis_available", lambda **kwargs: False)
    workers = operations_manager.list_active_workers()
    assert workers == []

    dash = operations_manager.get_operations_dashboard()
    assert dash.total_workers == 0
    assert dash.active_workers == 0
    assert dash.queued_jobs >= 0
    assert dash.running_jobs >= 0


def test_backup_manager_creates_real_archive_and_blocks_traversal(tmp_path: Path):
    """Backups must create compressed tar.gz archives with actual byte size and reject escapes."""
    from app.admin import _storage, backup_manager
    from app.config import settings

    models_dir = Path(settings.upload_dir) / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    sample = models_dir / "sample.txt"
    sample.write_text("hello-backup", encoding="utf-8")

    meta = backup_manager.create_filesystem_backup(["models"])
    archive_file = Path(_storage.BACKUP_DIR) / f"{meta.backup_id}.tar.gz"
    assert archive_file.exists()
    assert meta.size_bytes == archive_file.stat().st_size
    assert meta.size_bytes > 0

    sample.unlink()
    assert not sample.exists()
    assert backup_manager.restore_backup(meta.backup_id, confirm_overwrite=True) is True
    assert sample.read_text(encoding="utf-8") == "hello-backup"

    # Inject a malicious path-traversal tar archive and ensure restore rejects it cleanly
    malicious_id = "backup_evil_traversal"
    malicious_meta = Path(_storage.BACKUP_DIR) / f"{malicious_id}.json"
    malicious_meta.write_text(meta.model_copy(update={"backup_id": malicious_id}).model_dump_json(), encoding="utf-8")
    malicious_tar = Path(_storage.BACKUP_DIR) / f"{malicious_id}.tar.gz"
    with tarfile.open(malicious_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="../../escaped.txt")
        data = b"pwn"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    with pytest.raises(ValueError, match="escapes upload root"):
        backup_manager.restore_backup(malicious_id, confirm_overwrite=True)


def test_security_summary_counts_only_last_24h_failed_logins():
    """failed_logins_24h must exclude login failures older than 24 hours."""
    from app.admin import security_manager

    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(hours=30)).isoformat()
    recent_ts = (now - timedelta(hours=1)).isoformat()

    log_path = security_manager._log_file()
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write(
            f'{{"event_id":"1","timestamp":"{old_ts}","event_type":"login_failure","severity":"medium","details":"old"}}\n'
        )
        fh.write(
            f'{{"event_id":"2","timestamp":"{recent_ts}","event_type":"login_failure","severity":"medium","details":"recent"}}\n'
        )

    summary = security_manager.get_security_summary()
    assert summary.failed_logins_24h == 1
