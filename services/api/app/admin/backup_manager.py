"""Backup Manager — V7B.

Thread-safe, isolated filesystem backup management creating real compressed
``.tar.gz`` archives under ``uploads/admin/backups/`` with strict path-traversal
validation on restore.
"""

from __future__ import annotations

import os
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from app.admin import _storage
from app.admin._storage import atomic_write, ensure_dir, get_lock
from app.config import settings
from app.core.security import resolve_safe_path, validate_safe_id
from app.schemas.admin import BackupResponse

_ALLOWED_BACKUP_COMPONENTS = frozenset({
    "models",
    "experiments",
    "deployments",
    "monitoring",
    "admin",
    "workspaces",
    "pitfalls",
})


def _resolve_backup_targets(components: List[str], upload_root: Path) -> List[tuple[str, Path]]:
    requested = [c.strip().lower() for c in components if c and c.strip()]
    if not requested or "all" in requested:
        targets = sorted(_ALLOWED_BACKUP_COMPONENTS)
    else:
        invalid = [c for c in requested if c not in _ALLOWED_BACKUP_COMPONENTS]
        if invalid:
            raise ValueError(
                f"Unsupported backup component(s): {invalid}. Allowed: {sorted(_ALLOWED_BACKUP_COMPONENTS)}"
            )
        targets = sorted(set(requested))

    pairs: List[tuple[str, Path]] = []
    for name in targets:
        candidate = (upload_root / name).resolve()
        if candidate.is_relative_to(upload_root) and candidate.exists():
            pairs.append((name, candidate))
    return pairs


def create_filesystem_backup(components: List[str]) -> BackupResponse:
    """Create a compressed ``.tar.gz`` archive and persist backup metadata."""
    ensure_dir(_storage.BACKUP_DIR)
    ts = datetime.now(timezone.utc)
    backup_id = f"backup_{ts.strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"
    upload_root = Path(settings.upload_dir).resolve()
    archive_path = str(resolve_safe_path(_storage.BACKUP_DIR, f"{backup_id}.tar.gz", raise_http=False))
    meta_path = str(resolve_safe_path(_storage.BACKUP_DIR, f"{backup_id}.json", raise_http=False))
    targets = _resolve_backup_targets(components, upload_root)

    def _tar_filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
        # Exclude the backups directory itself to avoid recursive archive nesting.
        norm = tarinfo.name.replace("\\", "/")
        if norm == "admin/backups" or norm.startswith("admin/backups/"):
            return None
        return tarinfo

    lock = get_lock("backup")
    with lock:
        tmp_archive = f"{archive_path}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with tarfile.open(tmp_archive, "w:gz") as tf:
                for rel_name, src_path in targets:
                    tf.add(src_path, arcname=rel_name, filter=_tar_filter)
            os.replace(tmp_archive, archive_path)
            size_bytes = os.path.getsize(archive_path)
        finally:
            if os.path.exists(tmp_archive):
                os.remove(tmp_archive)

    meta = BackupResponse(
        backup_id=backup_id,
        timestamp=ts,
        size_bytes=size_bytes,
        components=components or [name for name, _ in targets],
        is_restorable=True,
    )
    atomic_write(meta_path, meta.model_dump_json(), "backup")
    return meta


def list_backups() -> List[BackupResponse]:
    """List all recorded backup entries sorted newest first."""
    ensure_dir(_storage.BACKUP_DIR)
    backups: List[BackupResponse] = []
    lock = get_lock("backup")
    with lock:
        for fname in sorted(os.listdir(_storage.BACKUP_DIR)):
            if not fname.endswith(".json"):
                continue
            path = os.path.join(_storage.BACKUP_DIR, fname)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    backups.append(BackupResponse.model_validate_json(f.read()))
            except Exception:
                pass
    backups.sort(key=lambda b: b.timestamp, reverse=True)
    return backups


def restore_backup(backup_id: str, confirm_overwrite: bool = False) -> bool:
    """Restore a verified ``.tar.gz`` backup safely under ``settings.upload_dir``."""
    if not confirm_overwrite:
        raise ValueError("Overwrite confirmation required to restore a backup. Set confirm_overwrite=true.")
    ensure_dir(_storage.BACKUP_DIR)
    safe_id = validate_safe_id(backup_id, "backup_id", raise_http=False)
    meta_path = str(resolve_safe_path(_storage.BACKUP_DIR, f"{safe_id}.json", raise_http=False))
    archive_path = str(resolve_safe_path(_storage.BACKUP_DIR, f"{safe_id}.tar.gz", raise_http=False))
    upload_root = Path(settings.upload_dir).resolve()
    upload_root.mkdir(parents=True, exist_ok=True)

    lock = get_lock("backup")
    with lock:
        if not os.path.exists(meta_path):
            raise FileNotFoundError(f"Backup '{backup_id}' not found.")
        if not os.path.exists(archive_path):
            raise FileNotFoundError(f"Backup archive for '{backup_id}' is missing.")
        with tarfile.open(archive_path, "r:gz") as tf:
            safe_members: List[tarfile.TarInfo] = []
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f"Unsafe link or device entry in backup archive: {member.name}")
                dest = (upload_root / member.name).resolve()
                if not dest.is_relative_to(upload_root):
                    raise ValueError(f"Backup archive entry escapes upload root: {member.name}")
                safe_members.append(member)
            for member in safe_members:
                tf.extract(member, path=upload_root)
    return True


def delete_backup(backup_id: str) -> bool:
    """Delete backup metadata and its archive file if present."""
    ensure_dir(_storage.BACKUP_DIR)
    safe_id = validate_safe_id(backup_id, "backup_id", raise_http=False)
    meta_path = str(resolve_safe_path(_storage.BACKUP_DIR, f"{safe_id}.json", raise_http=False))
    archive_path = str(resolve_safe_path(_storage.BACKUP_DIR, f"{safe_id}.tar.gz", raise_http=False))
    lock = get_lock("backup")
    with lock:
        removed = False
        for target in (meta_path, archive_path):
            if os.path.exists(target):
                os.remove(target)
                removed = True
        return removed
