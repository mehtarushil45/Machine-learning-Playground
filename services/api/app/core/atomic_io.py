"""Thread-safe atomic JSON persistence helpers for file-backed ML registries."""

from __future__ import annotations

import json
import os
import threading
import uuid
from typing import Any


def atomic_write_json(
    path: str | os.PathLike[str],
    data: Any,
    *,
    indent: int = 2,
    default: Any = str,
    lock: threading.RLock | threading.Lock | None = None,
) -> None:
    """Serialize *data* as JSON to *path* atomically via a unique temp file."""
    target = os.fspath(path)
    parent = os.path.dirname(target)
    tmp_path = f"{target}.{uuid.uuid4().hex[:8]}.tmp"

    def _write() -> None:
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=indent, default=default)
            os.replace(tmp_path, target)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    if lock is not None:
        with lock:
            _write()
    else:
        _write()
