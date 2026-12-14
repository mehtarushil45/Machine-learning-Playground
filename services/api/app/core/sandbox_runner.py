"""Sandboxed execution command builder and isolation capability probe.

Supports strict ephemeral Docker container execution (``--network=none``,
``--read-only``, dropped Linux capabilities, PID/RAM/CPU limits) as well as
controlled subprocess fallback with allowlisted environment variables.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger("apex_ml.sandbox_runner")


def is_docker_daemon_available(timeout_seconds: float = 1.5) -> bool:
    """Return True if the Docker CLI is present and the daemon responds."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    try:
        proc = subprocess.run(
            [docker_bin, "info", "--format", "{{.ServerVersion}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_seconds,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def resolve_sandbox_mode() -> str:
    """Resolve effective code-execution isolation mode ('container' or 'subprocess').

    Raises RuntimeError if container isolation is strictly required but unavailable.
    """
    from app.config import settings

    configured = (settings.code_execution_isolation_mode or "auto").strip().lower()
    require_container = bool(settings.code_execution_require_container)
    app_env = (settings.app_env or "development").strip().lower()

    if configured == "container" or require_container:
        if is_docker_daemon_available():
            return "container"
        raise RuntimeError(
            "Container sandbox isolation is required "
            "(CODE_EXECUTION_ISOLATION_MODE=container / CODE_EXECUTION_REQUIRE_CONTAINER=true), "
            "but the Docker daemon is unavailable."
        )

    if configured == "auto" and app_env in {"production", "prod", "staging"}:
        if is_docker_daemon_available():
            return "container"

    return "subprocess"


def build_execution_command(
    sandbox_dir: str,
    code_path: str,
    *,
    mode: str,
    memory_limit_mb: int,
    env: Dict[str, str],
) -> tuple[List[str], str]:
    """Return ``(argv, cwd)`` for launching user Python code under ``mode``."""
    if mode == "container":
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError("Docker CLI not found in PATH for container execution.")
        from app.config import settings

        sandbox_resolved = str(Path(sandbox_dir).resolve())
        script_name = Path(code_path).name
        cmd: List[str] = [
            docker_bin,
            "run",
            "--rm",
            "--network=none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=128m",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            f"--memory={max(128, int(memory_limit_mb))}m",
            "--cpus=1.0",
            "-v",
            f"{sandbox_resolved}:/workspace:rw",
            "-w",
            "/workspace",
        ]
        for key in (
            "PYTHONUNBUFFERED",
            "MLPG_SANDBOX",
            "PYTHONDONTWRITEBYTECODE",
            "OPENBLAS_NUM_THREADS",
            "OMP_NUM_THREADS",
            "MKL_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
        ):
            val = env.get(key)
            if val is not None:
                cmd.extend(["-e", f"{key}={val}"])
        cmd.extend(["-e", "PYTHONPATH=/workspace"])
        cmd.extend([settings.code_execution_container_image, "python3", script_name])
        return cmd, sandbox_dir

    return [sys.executable, code_path], sandbox_dir


def get_isolation_capabilities() -> Dict[str, Any]:
    """Return truthful live code-execution isolation diagnostics."""
    from app.config import settings

    docker_ready = is_docker_daemon_available(timeout_seconds=1.0)
    try:
        effective_mode = resolve_sandbox_mode()
        isolation_error: str | None = None
    except RuntimeError as exc:
        effective_mode = "blocked"
        isolation_error = str(exc)

    container_active = effective_mode == "container"
    return {
        "effective_mode": effective_mode,
        "configured_mode": settings.code_execution_isolation_mode,
        "container_required": bool(settings.code_execution_require_container),
        "container_runtime_available": docker_ready,
        "container_image": settings.code_execution_container_image,
        "secrets_scrubbed": True,
        "network_isolated": container_active,
        "filesystem_jail_isolated": container_active,
        "error": isolation_error,
    }
