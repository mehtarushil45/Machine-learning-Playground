"""Code Execution Service -- ML Playground Code Studio.

Runs user-submitted Python scripts in an isolated subprocess with:
  - Configurable timeout (default 90 s)
  - Controlled working directory (temp sandbox)
  - stdout / stderr capture
  - SSE-compatible streaming via async queue
  - SIGTERM + SIGKILL process stop
  - Automatic artifact detection (joblib, pkl, h5, onnx)
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, cast

import logging
import re
import shutil

from app.core.security import resolve_safe_path, validate_safe_id

logger = logging.getLogger("apex_ml.code_execution")

_DEFAULT_TIMEOUT_SECONDS = 90

# Global in-memory store  {exec_id -> ExecutionRecord}
_EXECUTIONS: Dict[str, "ExecutionRecord"] = {}


def is_redis_available(host: Optional[str] = None, port: Optional[int] = None, timeout: float = 0.5) -> bool:
    """Check if Redis broker is available for Celery / PubSub."""
    if os.environ.get("USE_CELERY", "").lower() in ("false", "0", "no"):
        return False
    try:
        if host is None or port is None:
            from urllib.parse import urlparse
            from app.config import settings
            parsed = urlparse(settings.redis_url)
            host = host or parsed.hostname or "localhost"
            port = port or parsed.port or 6379
        import socket
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


_ALLOWED_ENV_VARS: frozenset[str] = frozenset({
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "HOME", "USER",
    "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
    "APPDATA", "LOCALAPPDATA", "USERPROFILE",
})


_ARTIFACT_INTROSPECT_SCRIPT = """
import json, sys, joblib
pipe = joblib.load(sys.argv[1])
algo_name = "Code Studio Pipeline"
feat_cols, cat_cols, num_cols = [], [], []
is_cls = False
if hasattr(pipe, "named_steps"):
    for step_key in ("estimator", "classifier", "regressor", "model", "clf", "rf"):
        if step_key in pipe.named_steps:
            step_obj = pipe.named_steps[step_key]
            algo_name = type(step_obj).__name__
            is_cls = hasattr(step_obj, "classes_") or "classifier" in algo_name.lower() or "svc" in algo_name.lower()
            break
    else:
        if getattr(pipe, "steps", None):
            last_step = pipe.steps[-1][1]
            algo_name = type(last_step).__name__
            is_cls = hasattr(last_step, "classes_") or "classifier" in algo_name.lower()
    if "preprocessor" in pipe.named_steps:
        prep = pipe.named_steps["preprocessor"]
        trans_list = getattr(prep, "transformers_", None) or getattr(prep, "transformers", None)
        if trans_list:
            for tname, _, cols in trans_list:
                if isinstance(cols, (list, tuple, set)):
                    c_list = [str(c) for c in cols]
                    feat_cols.extend(c_list)
                    tl = str(tname).lower()
                    if tname in ("categorical", "cat", "boolean") or "cat" in tl:
                        cat_cols.extend(c_list)
                    elif tname in ("numeric", "num") or "num" in tl:
                        num_cols.extend(c_list)
else:
    algo_name = type(pipe).__name__
    algo_lower_fallback = algo_name.lower()
    if "regressor" in algo_lower_fallback or "regression" in algo_lower_fallback:
        is_cls = hasattr(pipe, "classes_")
    else:
        is_cls = hasattr(pipe, "classes_") or "classifier" in algo_lower_fallback or "svc" in algo_lower_fallback
if not feat_cols:
    if hasattr(pipe, "feature_names_in_"):
        feat_cols = [str(c) for c in pipe.feature_names_in_]
    elif hasattr(pipe, "named_steps"):
        for s_obj in pipe.named_steps.values():
            if hasattr(s_obj, "feature_names_in_"):
                feat_cols = [str(c) for c in s_obj.feature_names_in_]
                break
    elif getattr(pipe, "steps", None):
        for _, s_obj in pipe.steps:
            if hasattr(s_obj, "feature_names_in_"):
                feat_cols = [str(c) for c in s_obj.feature_names_in_]
                break
print(json.dumps({
    "algo_name": algo_name,
    "is_cls": bool(is_cls),
    "feature_columns": feat_cols,
    "categorical_columns": cat_cols,
    "numeric_columns": num_cols,
}))
""".strip()


async def _introspect_artifact_in_sandbox(art_src: str, sandbox: str, env: Dict[str, str]) -> Dict[str, Any]:
    """Introspect trained artifact in a short-lived child subprocess instead of unpickling inside the API process."""
    default: Dict[str, Any] = {
        "algo_name": "Code Studio Pipeline",
        "is_cls": False,
        "feature_columns": [],
        "categorical_columns": [],
        "numeric_columns": [],
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _ARTIFACT_INTROSPECT_SCRIPT, art_src,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=sandbox,
            env=env,
        )
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        if proc.returncode == 0 and out_b:
            parsed = json.loads(out_b.decode("utf-8", errors="replace").strip().splitlines()[-1])
            if isinstance(parsed, dict):
                default.update(parsed)
    except Exception:
        pass
    return default


@dataclass
class ExecutionRecord:
    exec_id:             str
    status:              str          # queued | running | completed | failed | cancelled | timed_out | out_of_memory
    code:                str
    dataset_id:          Optional[str]
    filename:            str
    project_id:          Optional[str]     = "default_project"
    started_at:          Optional[float]   = None
    finished_at:         Optional[float]   = None
    duration_seconds:    Optional[float]   = None
    exit_code:           Optional[int]     = None
    stdout:              str               = ""
    stderr:              str               = ""
    artifacts:           List[str]         = field(default_factory=list)
    registered_model_id: Optional[str]     = None
    error:               Optional[str]     = None
    is_celery:           bool              = False
    queue_position:      Optional[int]     = None
    timeout:             int               = _DEFAULT_TIMEOUT_SECONDS
    memory_limit_mb:     int               = 512
    is_truncated:        bool              = False
    raw_output:          str               = ""
    owner_id:            Optional[str]     = None
    organisation_id:     Optional[str]     = None
    extra_env:           Dict[str, str]    = field(default_factory=dict)
    _queue:              "asyncio.Queue[Optional[str]]" = field(default_factory=asyncio.Queue)
    _process:            Optional[asyncio.subprocess.Process] = None
    _sandbox:            Optional[str]     = None


# Concurrency tracking per project / user
_ACTIVE_PROJECT_RUNS: Dict[str, str] = {}  # project_id -> exec_id
_PROJECT_QUEUES: Dict[str, List[str]] = {}  # project_id -> list of waiting exec_ids


async def _kill_process_tree(proc: Optional[asyncio.subprocess.Process], sig: int = 15) -> None:
    """Recursively kill a process and its child processes across platforms."""
    if proc is None:
        return
    pid = proc.pid
    if sys.platform != "win32":
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.send_signal(sig)
            except Exception:
                pass
    else:
        try:
            import subprocess
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=3,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


async def _watch_celery_execution(rec: ExecutionRecord) -> None:
    """Monitor Celery worker progress in Redis, sync local record, and auto-dispatch queued runs."""
    import json
    proj_key = rec.project_id or "default_project"
    start_time = time.monotonic()
    max_wait = rec.timeout + 20

    while time.monotonic() - start_time < max_wait:
        await asyncio.sleep(0.5)
        try:
            from app.redis_client import get_redis
            redis_client = await get_redis()
            raw = await redis_client.get(f"mlpg:exec:record:{rec.exec_id}")
            if raw:
                data = json.loads(raw)
                st = data.get("status")
                rec.status = st or rec.status
                rec.exit_code = data.get("exit_code", rec.exit_code)
                rec.stdout = data.get("stdout", rec.stdout)
                rec.stderr = data.get("stderr", rec.stderr)
                rec.artifacts = data.get("artifacts", rec.artifacts)
                rec.registered_model_id = data.get("registered_model_id", rec.registered_model_id)
                rec.error = data.get("error", rec.error)
                rec.duration_seconds = data.get("duration_seconds")
                if st in ("completed", "failed", "stopped", "cancelled", "timed_out", "out_of_memory"):
                    rec.finished_at = time.monotonic()
                    break
        except Exception as poll_exc:
            logger.debug("Error watching Celery execution %s: %s", rec.exec_id, poll_exc)

    _finish_project_execution(proj_key, rec.exec_id)


def _finish_project_execution(project_id: str, finished_exec_id: str) -> None:
    """Release active project execution slot and auto-dispatch next queued run."""
    if _ACTIVE_PROJECT_RUNS.get(project_id) == finished_exec_id:
        _ACTIVE_PROJECT_RUNS.pop(project_id, None)

    q = _PROJECT_QUEUES.get(project_id, [])
    while q:
        next_id = q.pop(0)
        next_rec = get_execution(next_id)
        if next_rec and next_rec.status == "queued":
            _ACTIVE_PROJECT_RUNS[project_id] = next_id
            next_rec.queue_position = None
            next_rec.status = "running"
            next_rec.started_at = time.monotonic()
            logger.info("Dequeued and starting execution %s for project %s", next_id, project_id)

            should_use_celery = (
                os.environ.get("USE_CELERY", "1").lower() not in ("false", "0", "no")
                and is_redis_available()
            )
            if should_use_celery:
                try:
                    from services.worker.tasks.code_execution_task import execute_code_sandbox
                    next_rec.is_celery = True
                    cast(Any, execute_code_sandbox).delay(
                        exec_id=next_rec.exec_id,
                        code=next_rec.code,
                        filename=next_rec.filename,
                        dataset_id=next_rec.dataset_id,
                        timeout=next_rec.timeout,
                    )
                    asyncio.create_task(_watch_celery_execution(next_rec))
                    break
                except Exception as exc:
                    logger.warning("Celery dispatch for queued job failed: %s", exc)
                    next_rec.is_celery = False

            asyncio.create_task(_run_execution(next_rec, timeout=next_rec.timeout, extra_env=next_rec.extra_env))
            break


def _detect_artifacts(sandbox: str) -> List[str]:
    artifact_exts = {".joblib", ".pkl", ".pickle", ".h5", ".pt", ".onnx", ".safetensors", ".cbm"}
    found = []
    for root, _, files in os.walk(sandbox):
        for fname in files:
            if Path(fname).suffix.lower() in artifact_exts:
                found.append(fname)
    return found


MAX_STREAM_LINES = 5000

async def _stream_output(
    stream: Optional[asyncio.StreamReader],
    buffer: List[str],
    queue: "asyncio.Queue[Optional[str]]",
    rec: Optional["ExecutionRecord"] = None,
    prefix: str = "",
) -> None:
    if stream is None:
        return
    try:
        async for raw_line in stream:
            if len(buffer) >= MAX_STREAM_LINES:
                if rec is not None:
                    rec.is_truncated = True
                warning_msg = f"{prefix}[ML Playground] Output limit exceeded ({MAX_STREAM_LINES} lines capped). Download complete raw output from the toolbar."
                buffer.append(warning_msg)
                await queue.put(warning_msg)
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip()
            tagged = f"{prefix}{line}" if prefix else line
            buffer.append(tagged)
            await queue.put(tagged)
    except (asyncio.CancelledError, Exception):
        pass


async def start_execution(
    *,
    code: str,
    dataset_id: Optional[str] = None,
    filename: str = "train.py",
    project_id: Optional[str] = "default_project",
    timeout: int = _DEFAULT_TIMEOUT_SECONDS,
    memory_limit_mb: int = 512,
    extra_env: Optional[Dict[str, str]] = None,
    prefer_celery: Optional[bool] = None,
    owner_id: Optional[str] = None,
    organisation_id: Optional[str] = None,
) -> ExecutionRecord:
    exec_id = str(uuid.uuid4())
    proj_key = project_id or "default_project"
    safe_filename = validate_safe_id(filename, label="filename", raise_http=False)

    active_id = _ACTIVE_PROJECT_RUNS.get(proj_key)
    if active_id:
        active_rec = get_execution(active_id)
        if active_rec is None or active_rec.status not in ("running", "queued"):
            _ACTIVE_PROJECT_RUNS.pop(proj_key, None)
            active_id = None
        elif active_rec.started_at and (time.monotonic() - active_rec.started_at > active_rec.timeout + 10):
            logger.warning("Active run %s for project %s timed out/stale. Clearing.", active_id, proj_key)
            _ACTIVE_PROJECT_RUNS.pop(proj_key, None)
            active_id = None

    rec = ExecutionRecord(
        exec_id=exec_id,
        status="queued",
        code=code,
        dataset_id=dataset_id,
        filename=safe_filename,
        project_id=proj_key,
        timeout=timeout,
        memory_limit_mb=memory_limit_mb,
        owner_id=owner_id,
        organisation_id=organisation_id,
        extra_env=extra_env or {},
    )
    _EXECUTIONS[exec_id] = rec

    if active_id:
        q = _PROJECT_QUEUES.setdefault(proj_key, [])
        q.append(exec_id)
        rec.queue_position = len(q)
        rec.status = "queued"
        logger.info("Queued execution %s at position %d for project %s", exec_id, rec.queue_position, proj_key)
        return rec

    _ACTIVE_PROJECT_RUNS[proj_key] = exec_id
    rec.status = "running"
    rec.started_at = time.monotonic()

    # Check Celery dispatch availability
    should_use_celery = prefer_celery if prefer_celery is not None else (
        os.environ.get("USE_CELERY", "1").lower() not in ("false", "0", "no") and is_redis_available()
    )

    if should_use_celery:
        try:
            from services.worker.tasks.code_execution_task import execute_code_sandbox
            rec.is_celery = True
            cast(Any, execute_code_sandbox).delay(
                exec_id=exec_id,
                code=code,
                filename=filename,
                dataset_id=dataset_id,
                timeout=timeout,
            )
            asyncio.create_task(_watch_celery_execution(rec))
            logger.info("Dispatched code execution %s to Celery worker sandbox.", exec_id)
            return rec
        except Exception as exc:
            logger.warning("Celery dispatch failed: %s. Falling back to local execution sandbox.", exc)
            rec.is_celery = False

    asyncio.create_task(_run_execution(rec, timeout=timeout, extra_env=extra_env or {}))
    return rec


async def _run_execution(
    rec: ExecutionRecord,
    *,
    timeout: int,
    extra_env: Dict[str, str],
) -> None:
    from app.config import settings

    if (
        getattr(settings, "app_env", "development").strip().lower() in {"production", "prod", "staging"}
        and os.environ.get("ALLOW_LOCAL_CODE_EXECUTION", "").strip().lower() not in ("1", "true", "yes")
    ):
        rec.status = "failed"
        rec.error = "Local API-process code execution is disabled in strict environments; Celery worker sandbox required."
        rec.finished_at = time.monotonic()
        await rec._queue.put(f"[ERROR] {rec.error}")
        await rec._queue.put(None)
        _finish_project_execution(rec.project_id or "default_project", rec.exec_id)
        return

    sandbox = tempfile.mkdtemp(prefix="mlpg_exec_")
    rec._sandbox = sandbox
    rec.status = "running"
    rec.started_at = time.monotonic()

    try:
        code_path = str(resolve_safe_path(sandbox, rec.filename, raise_http=False))
        with open(code_path, "w", encoding="utf-8") as f:
            f.write(rec.code)
    except Exception as exc:
        rec.status = "failed"
        rec.error = f"Failed to write code to sandbox: {exc}"
        rec.finished_at = time.monotonic()
        await rec._queue.put(f"[ERROR] {rec.error}")
        await rec._queue.put(None)
        shutil.rmtree(sandbox, ignore_errors=True)
        _finish_project_execution(rec.project_id or "default_project", rec.exec_id)
        return

    # Stage workspace files and folders into execution sandbox
    if rec.project_id:
        try:
            from app.services.workspace_filesystem_service import get_project_workspace_root
            ws_root = get_project_workspace_root(rec.project_id)
            for item in ws_root.iterdir():
                if item.name == "outputs" or item.name.startswith("."):
                    continue
                dest_item = os.path.join(sandbox, item.name)
                if item.is_dir() and not os.path.exists(dest_item):
                    shutil.copytree(item, dest_item)
                elif item.is_file() and not os.path.exists(dest_item):
                    shutil.copy2(item, dest_item)
        except Exception as ws_err:
            logger.debug("Workspace staging error: %s", ws_err)

    # Ensure outputs directory exists in sandbox
    os.makedirs(os.path.join(sandbox, "outputs"), exist_ok=True)

    # Stage dataset CSV into execution sandbox so pd.read_csv resolves correctly
    primary_csv: Optional[str] = None
    try:
        from services.worker.core.dataset_loader import find_dataset_path

        csv_refs = re.findall(r'[\'"]([^\'"]+\.(?:csv|parquet|pq))[\'"]', rec.code)
        staged_files: set[str] = set()

        if rec.dataset_id:
            try:
                primary_csv = find_dataset_path(rec.dataset_id)
                if primary_csv and os.path.isfile(primary_csv):
                    bname = os.path.basename(primary_csv)
                    shutil.copy2(primary_csv, resolve_safe_path(sandbox, bname, raise_http=False))
                    staged_files.add(bname)
                    shutil.copy2(primary_csv, resolve_safe_path(sandbox, "dataset.csv", raise_http=False))
                    staged_files.add("dataset.csv")
            except Exception as d_exc:
                logger.debug("Dataset path lookup failed for %s: %s", rec.dataset_id, d_exc)

        # Inspect Python source for any referenced dataset filenames (e.g. pd.read_csv('housing.csv'))
        for ref in csv_refs:
            ref_base = os.path.basename(ref)
            if not ref_base or ref_base in staged_files:
                continue
            try:
                ref_dest = resolve_safe_path(sandbox, ref_base, raise_http=False)
                if ref_dest.exists():
                    continue
                found_ref = find_dataset_path(ref_base)
                if found_ref and os.path.isfile(found_ref):
                    shutil.copy2(found_ref, ref_dest)
                    staged_files.add(ref_base)
                    if not primary_csv:
                        primary_csv = found_ref
                        shutil.copy2(found_ref, resolve_safe_path(sandbox, "dataset.csv", raise_http=False))
                        staged_files.add("dataset.csv")
            except Exception as ref_exc:
                logger.debug("Could not resolve referenced dataset %s: %s", ref_base, ref_exc)

        # If code references a CSV but we only found primary_csv under another name, copy primary to ref name
        if primary_csv and os.path.isfile(primary_csv):
            for ref in csv_refs:
                ref_base = os.path.basename(ref)
                if not ref_base:
                    continue
                dest = resolve_safe_path(sandbox, ref_base, raise_http=False)
                if not dest.exists():
                    shutil.copy2(primary_csv, dest)
                    staged_files.add(ref_base)
    except Exception as stage_exc:
        logger.warning("Error staging dataset files into execution sandbox: %s", stage_exc)

    # Stage demo dataset.csv ONLY when no dataset_id was requested (blank scratchpad execution)
    dest_canonical = os.path.join(sandbox, "dataset.csv")
    if not rec.dataset_id and not os.path.exists(dest_canonical) and primary_csv is None:
        try:
            import numpy as np
            import pandas as pd
            np.random.seed(42)
            n_samples = 120
            demo_df = pd.DataFrame({
                "feature_0": np.random.randn(n_samples),
                "feature_1": np.random.randn(n_samples) * 2 + 1,
                "f1": np.random.randn(n_samples),
                "f2": np.random.randn(n_samples),
                "f3": np.random.randn(n_samples),
                "age": np.random.randint(20, 65, size=n_samples),
                "income": np.random.randint(30000, 120000, size=n_samples),
                "category": np.random.choice(["A", "B", "C"], size=n_samples),
                "target": np.random.choice([0, 1], size=n_samples),
            })
            demo_df.to_csv(dest_canonical, index=False)
        except Exception as syn_exc:
            logger.debug("Local scratchpad dataset generation failed: %s", syn_exc)
    elif rec.dataset_id and primary_csv is None:
        logger.warning("Requested dataset_id '%s' could not be staged into sandbox.", rec.dataset_id)

    # Clean, isolated execution environment: strict allowlist of harmless variables only
    env = {
        k: v for k, v in os.environ.items()
        if k in _ALLOWED_ENV_VARS or k.upper() in _ALLOWED_ENV_VARS
    }
    env.update(extra_env)
    env["PYTHONPATH"] = sandbox
    env["PYTHONUNBUFFERED"] = "1"
    env["MLPG_SANDBOX"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "2"
    env["OMP_NUM_THREADS"] = "2"
    env["MKL_NUM_THREADS"] = "2"
    env["NUMEXPR_NUM_THREADS"] = "2"

    stdout_lines: List[str] = []
    stderr_lines: List[str] = []

    effective_mem_limit_mb = max(rec.memory_limit_mb, 4096)

    from app.core.sandbox_runner import build_execution_command, resolve_sandbox_mode

    try:
        try:
            sandbox_mode = resolve_sandbox_mode()
        except RuntimeError as iso_exc:
            rec.status = "failed"
            rec.error = str(iso_exc)
            rec.finished_at = time.monotonic()
            await rec._queue.put(f"[ERROR] {rec.error}")
            await rec._queue.put(None)
            _finish_project_execution(rec.project_id or "default_project", rec.exec_id)
            return

        exec_argv, exec_cwd = build_execution_command(
            sandbox,
            code_path,
            mode=sandbox_mode,
            memory_limit_mb=effective_mem_limit_mb,
            env=env,
        )

        preexec = None
        if sandbox_mode == "subprocess" and sys.platform != "win32":
            def _preexec_sandbox():
                os.setsid()
                try:
                    import resource
                    limit_bytes = effective_mem_limit_mb * 1024 * 1024
                    resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
                except Exception:
                    pass
            preexec = _preexec_sandbox

        kwargs: Dict[str, Any] = {}
        if preexec is not None:
            kwargs["preexec_fn"] = preexec

        proc = await asyncio.create_subprocess_exec(
            *exec_argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=exec_cwd,
            env=env if sandbox_mode == "subprocess" else None,
            **kwargs,
        )
        rec._process = proc
        await rec._queue.put(f"[ML Playground] Starting: {rec.filename}")

        stream_tasks = []
        if proc.stdout is not None:
            stream_tasks.append(_stream_output(proc.stdout, stdout_lines, rec._queue, rec=rec))
        if proc.stderr is not None:
            stream_tasks.append(_stream_output(proc.stderr, stderr_lines, rec._queue, rec=rec, prefix="[stderr] "))
        stream_tasks.append(proc.wait())

        await asyncio.wait_for(
            asyncio.gather(*stream_tasks),
            timeout=timeout,
        )

        rec.exit_code = proc.returncode
        rec.stdout = "\n".join(stdout_lines)
        rec.stderr = "\n".join(stderr_lines)

        is_oom = any("MemoryError" in line or "allocate" in line.lower() for line in stderr_lines) or proc.returncode in (137, -9)

        if is_oom:
            rec.status = "out_of_memory"
            rec.exit_code = 137
            rec.error = f"Out of memory: execution exceeded limit of {effective_mem_limit_mb}MB."
            await rec._queue.put(f"[ML Playground] OUT OF MEMORY: Exceeded {effective_mem_limit_mb}MB limit.")
        elif proc.returncode == 0:
            rec.artifacts = _detect_artifacts(sandbox)
            if rec.artifacts:
                await rec._queue.put(f"[ML Playground] Artifacts: {', '.join(rec.artifacts)}")
                for art in rec.artifacts:
                    if art.endswith(".joblib") or art.endswith(".pkl"):
                        try:
                            from app.ml.model_registry import register_model, _REGISTRY_ROOT
                            art_src = str(resolve_safe_path(sandbox, Path(art).name, raise_http=False))
                            model_id = f"model-exec-{rec.exec_id[:8]}"
                            dest_dir = os.path.join(_REGISTRY_ROOT, model_id)
                            os.makedirs(dest_dir, exist_ok=True)
                            dest_model_path = os.path.join(dest_dir, "model.joblib")
                            shutil.copy2(art_src, dest_model_path)

                            # Introspect trained pipeline/estimator inside child subprocess (never unpickle in API process)
                            meta_info = await _introspect_artifact_in_sandbox(art_src, sandbox, env)
                            algo_name = str(meta_info.get("algo_name") or "Code Studio Pipeline")
                            feat_cols = list(meta_info.get("feature_columns") or [])
                            cat_cols = list(meta_info.get("categorical_columns") or [])
                            num_cols = list(meta_info.get("numeric_columns") or [])
                            is_cls = bool(meta_info.get("is_cls", False))

                            algo_lower = algo_name.lower()
                            if "regressor" in algo_lower or "regression" in algo_lower:
                                detected_prob_type = "regression"
                            elif is_cls or "classifier" in algo_lower:
                                detected_prob_type = "classification"
                            else:
                                detected_prob_type = "regression"

                            model_meta = {
                                "model_id": model_id,
                                "job_id": f"exec-{rec.exec_id[:8]}",
                                "algorithm": algo_name,
                                "model_path": dest_model_path,
                                "dataset_id": rec.dataset_id or "dataset.csv",
                                "problem_type": detected_prob_type,
                                "feature_columns": feat_cols,
                                "categorical_columns": cat_cols,
                                "numeric_columns": num_cols,
                                "lineage": {
                                    "feature_columns": feat_cols,
                                    "categorical_columns": cat_cols,
                                    "numeric_columns": num_cols,
                                    "lineage_id": f"lin-{rec.exec_id[:8]}",
                                },
                                "target_column": "target",
                                "status": "ACTIVE",
                                "owner": rec.owner_id or "code-studio",
                                "organisation_id": rec.organisation_id,
                                "description": f"Model trained via Code Studio execution ({rec.filename})",
                            }
                            register_model(model_meta)

                            # Sync to Redis cache for cross-tier resiliency
                            try:
                                from app.config import settings
                                import redis
                                import base64
                                r_url = getattr(settings, "redis_url", None) or os.getenv("REDIS_URL", "redis://localhost:6379/0")
                                sync_r = redis.from_url(r_url, decode_responses=True)
                                try:
                                    raw_meta = json.dumps(model_meta)
                                    sync_r.set(f"mlpg:registry:model:{model_id}", raw_meta, ex=2592000)
                                    sync_r.set(f"mlpg:registry:model:exec-{rec.exec_id[:8]}", raw_meta, ex=2592000)
                                    if os.path.exists(dest_model_path):
                                        with open(dest_model_path, "rb") as bf:
                                            b64_bytes = base64.b64encode(bf.read()).decode("ascii")
                                            sync_r.set(f"mlpg:model:binary:{model_id}", b64_bytes, ex=604800)
                                            sync_r.set(f"mlpg:model:binary:exec-{rec.exec_id[:8]}", b64_bytes, ex=604800)
                                finally:
                                    try:
                                        sync_r.close()
                                    except Exception:
                                        pass
                            except Exception as sync_exc:
                                logger.warning("Failed to sync code execution model to Redis: %s", sync_exc)

                            rec.registered_model_id = model_id
                            await rec._queue.put(f"[ML Playground] Model registered in Model Registry: {model_id}")
                            break
                        except Exception as reg_exc:
                            logger.warning("Failed to auto-register code execution model: %s", reg_exc)

            # Sync generated outputs and artifacts back to project workspace outputs directory
            if rec.project_id:
                try:
                    from app.services.workspace_filesystem_service import get_project_workspace_root
                    ws_root = get_project_workspace_root(rec.project_id)
                    ws_outputs = ws_root / "outputs"
                    os.makedirs(ws_outputs, exist_ok=True)

                    sandbox_outputs = os.path.join(sandbox, "outputs")
                    if os.path.isdir(sandbox_outputs):
                        for f in os.listdir(sandbox_outputs):
                            src_f = resolve_safe_path(sandbox_outputs, f, raise_http=False)
                            if src_f.is_file() and not src_f.is_symlink():
                                dst_f = resolve_safe_path(ws_outputs, Path(f).name, raise_http=False)
                                shutil.copy2(src_f, dst_f)

                    for art in (rec.artifacts or []):
                        art_src = resolve_safe_path(sandbox, Path(art).name, raise_http=False)
                        if art_src.is_file() and not art_src.is_symlink():
                            art_dst = resolve_safe_path(ws_outputs, Path(art).name, raise_http=False)
                            shutil.copy2(art_src, art_dst)
                except Exception as sync_back_err:
                    logger.debug("Artifact sync-back error: %s", sync_back_err)
            rec.status = "completed"
            await rec._queue.put("[ML Playground] Completed (exit 0).")
        else:
            rec.status = "failed"
            rec.error = rec.stderr or rec.stdout or f"Execution failed with exit code {proc.returncode}."
            await rec._queue.put(f"[ML Playground] Failed (exit {proc.returncode}).")

    except asyncio.TimeoutError:
        rec.status = "timed_out"
        rec.exit_code = 124
        rec.error = f"Execution timed out after {timeout}s."
        await rec._queue.put(f"[ML Playground] TIMEOUT after {timeout}s.")
        try:
            if rec._process:
                await _kill_process_tree(rec._process, 9)
        except Exception:
            pass

    except Exception as exc:
        rec.status = "failed"
        rec.error = str(exc)
        await rec._queue.put(f"[ML Playground] Error: {exc}")

    finally:
        rec.finished_at = time.monotonic()
        rec.raw_output = rec.stdout + ("\n" + rec.stderr if rec.stderr else "")
        await rec._queue.put(None)
        shutil.rmtree(sandbox, ignore_errors=True)
        _finish_project_execution(rec.project_id or "default_project", rec.exec_id)


async def stop_execution(exec_id: str) -> bool:
    rec = get_execution(exec_id)
    if rec is None:
        return False
    proj_key = rec.project_id or "default_project"

    # If currently queued, remove from queue
    if rec.status == "queued" and proj_key in _PROJECT_QUEUES:
        if exec_id in _PROJECT_QUEUES[proj_key]:
            _PROJECT_QUEUES[proj_key].remove(exec_id)
        rec.status = "cancelled"
        rec.exit_code = 130
        await rec._queue.put("[ML Playground] Cancelled while in queue.")
        await rec._queue.put(None)
        _finish_project_execution(proj_key, exec_id)
        return True

    # If local process running
    if rec._process is not None:
        try:
            await _kill_process_tree(rec._process, 15)
            try:
                await asyncio.wait_for(rec._process.wait(), timeout=2)
            except asyncio.TimeoutError:
                await _kill_process_tree(rec._process, 9)
            rec.status = "cancelled"
            rec.exit_code = 130
            await rec._queue.put("[ML Playground] Stopped by user.")
            await rec._queue.put(None)
            _finish_project_execution(proj_key, exec_id)
            return True
        except Exception:
            return False

    # Publish stop event to Redis if Celery/Redis
    try:
        from app.redis_client import get_redis
        redis_client = await get_redis()
        import json
        stop_evt = json.dumps({"type": "system", "data": "[ML Playground] Execution stopped by user."})
        await redis_client.publish(f"mlpg:exec:stream:{exec_id}", stop_evt)
        await redis_client.rpush(f"mlpg:exec:logs:{exec_id}", stop_evt)
        rec.status = "cancelled"
        rec.exit_code = 130
        _finish_project_execution(proj_key, exec_id)
        return True
    except Exception:
        return False


async def stream_execution_events(exec_id: str) -> AsyncGenerator[Dict[str, Any], None]:
    """Yield parsed execution event dicts from Redis pub/sub or in-memory queue."""
    import json
    rec = get_execution(exec_id)
    if rec is None:
        yield {"type": "error", "error": f"Execution {exec_id} not found."}
        return

    # If currently queued, emit queued event first
    if rec.status == "queued":
        yield {
            "type": "queued",
            "position": rec.queue_position or 1,
            "exec_id": exec_id,
        }

    # 1. Attempt Redis pub/sub streaming if available
    try:
        from app.redis_client import get_redis
        redis_client = await get_redis()

        # Subscribe to real-time pubsub stream FIRST so no events are lost
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(f"mlpg:exec:stream:{exec_id}")
        replayed_count = 0
        terminal_seen = False

        try:
            # Replay any buffered logs already published before subscription
            logs = await redis_client.lrange(f"mlpg:exec:logs:{exec_id}", 0, -1)
            replayed_count = len(logs)
            for raw in logs:
                try:
                    event = json.loads(raw)
                    yield event
                    if event.get("type") in ("exit", "error"):
                        terminal_seen = True
                        break
                except Exception:
                    pass

            if terminal_seen:
                return

            idle_ticks = 0
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
                if msg and msg.get("type") == "message":
                    idle_ticks = 0
                    raw_data = msg.get("data")
                    if raw_data:
                        try:
                            event = json.loads(raw_data)
                            yield event
                            if event.get("type") in ("exit", "error"):
                                break
                        except Exception:
                            pass
                else:
                    idle_ticks += 1
                    # Check if execution finished in redis record asynchronously
                    try:
                        raw_rec = await redis_client.get(f"mlpg:exec:record:{exec_id}")
                        if raw_rec:
                            rec_data = json.loads(raw_rec)
                            st = rec_data.get("status")
                            if st in ("completed", "failed", "stopped", "cancelled", "timed_out", "out_of_memory"):
                                # If completed, replay any remaining logs from buffer before exit
                                latest_logs = await redis_client.lrange(f"mlpg:exec:logs:{exec_id}", replayed_count, -1)
                                for r_raw in latest_logs:
                                    try:
                                        r_evt = json.loads(r_raw)
                                        if r_evt.get("type") not in ("exit", "error"):
                                            yield r_evt
                                    except Exception:
                                        pass
                                yield {
                                    "type": "exit",
                                    "exit_code": rec_data.get("exit_code"),
                                    "status": st,
                                    "duration_seconds": rec_data.get("duration_seconds"),
                                    "artifacts": rec_data.get("artifacts", []),
                                    "model_id": rec_data.get("registered_model_id"),
                                    "is_truncated": rec_data.get("is_truncated", False),
                                }
                                break
                    except Exception:
                        pass

                    if rec.status in ("completed", "failed", "stopped", "cancelled", "timed_out", "out_of_memory"):
                        duration = None
                        if rec.started_at and rec.finished_at:
                            duration = round(rec.finished_at - rec.started_at, 2)
                        yield {
                            "type": "exit",
                            "exit_code": rec.exit_code,
                            "status": rec.status,
                            "duration_seconds": duration,
                            "artifacts": rec.artifacts,
                            "model_id": rec.registered_model_id,
                            "is_truncated": rec.is_truncated,
                        }
                        break

                    if idle_ticks % 4 == 0:
                        yield {"type": "heartbeat"}
                    if idle_ticks >= 180:  # 90 seconds timeout without messages
                        break
        finally:
            await pubsub.unsubscribe(f"mlpg:exec:stream:{exec_id}")
            await pubsub.close()
        return
    except Exception as exc:
        logger.debug("Redis stream unavailable, falling back to local queue: %s", exc)

    # 2. Local fallback via in-memory queue
    while True:
        try:
            line = await asyncio.wait_for(rec._queue.get(), timeout=30)
        except asyncio.TimeoutError:
            yield {"type": "heartbeat"}
            if rec.status not in ("queued", "running"):
                break
            continue

        if line is None:
            duration = None
            if rec.started_at and rec.finished_at:
                duration = round(rec.finished_at - rec.started_at, 2)
            yield {
                "type": "exit",
                "exit_code": rec.exit_code,
                "status": rec.status,
                "duration_seconds": duration,
                "artifacts": rec.artifacts,
                "model_id": rec.registered_model_id,
                "is_truncated": rec.is_truncated,
            }
            break

        if line.startswith("[stderr] "):
            yield {"type": "stderr", "data": line[9:]}
        elif line.startswith("[ML Playground]"):
            yield {"type": "system", "data": line}
        elif line.startswith("[ERROR]") or line.startswith("[Error]"):
            yield {"type": "error", "error": line}
        else:
            yield {"type": "stdout", "data": line}


async def stream_execution(exec_id: str) -> AsyncGenerator[str, None]:
    import json as _json
    async for event in stream_execution_events(exec_id):
        yield f"data: {_json.dumps(event)}\n\n"


def get_execution(exec_id: str) -> Optional[ExecutionRecord]:
    rec = _EXECUTIONS.get(exec_id)
    # Check Redis for record if available
    try:
        import json
        import redis
        from app.config import settings
        r = redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=0.5)
        raw = r.get(f"mlpg:exec:record:{exec_id}")
        if raw:
            data = json.loads(raw)
            if rec is None:
                rec = ExecutionRecord(
                    exec_id=exec_id,
                    status=data.get("status", "unknown"),
                    code=data.get("code", ""),
                    dataset_id=data.get("dataset_id"),
                    filename=data.get("filename", "train.py"),
                )
                _EXECUTIONS[exec_id] = rec
            rec.status = data.get("status", rec.status)
            rec.started_at = data.get("started_at", rec.started_at)
            rec.finished_at = data.get("finished_at", rec.finished_at)
            rec.exit_code = data.get("exit_code", rec.exit_code)
            rec.stdout = data.get("stdout", rec.stdout)
            rec.stderr = data.get("stderr", rec.stderr)
            rec.artifacts = data.get("artifacts", rec.artifacts)
            rec.registered_model_id = data.get("registered_model_id", rec.registered_model_id)
            rec.error = data.get("error", rec.error)
    except Exception:
        pass
    return rec


def list_executions(
    *,
    owner_id: Optional[str] = None,
    organisation_id: Optional[str] = None,
    include_org: bool = False,
) -> List[Dict[str, Any]]:
    result = []
    for rec in _EXECUTIONS.values():
        if owner_id is not None:
            is_mine = rec.owner_id == owner_id
            same_org = include_org and organisation_id is not None and rec.organisation_id == organisation_id
            if not (is_mine or same_org):
                continue
        duration = None
        if rec.started_at and rec.finished_at:
            duration = round(rec.finished_at - rec.started_at, 2)
        result.append({
            "exec_id": rec.exec_id,
            "filename": rec.filename,
            "status": rec.status,
            "exit_code": rec.exit_code,
            "artifacts": rec.artifacts,
            "duration_seconds": duration,
            "error": rec.error,
            "dataset_id": rec.dataset_id,
        })
    return result

