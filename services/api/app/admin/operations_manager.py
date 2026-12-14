"""Operations Manager — V7B.

Provides live insights into Celery workers and job execution state across
in-memory stores, PostgreSQL ``jobs`` records, and optional Celery inspection.
Retry/cancel signals are written atomically to isolated admin storage.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
from uuid import uuid4

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import _storage
from app.admin._storage import atomic_write, ensure_dir
from app.core.security import resolve_safe_path, validate_safe_id
from app.models.job import Job
from app.schemas.admin import OperationsDashboard, WorkerStatus

logger = logging.getLogger("apex_ml.admin.operations")


def _inspect_live_celery_workers() -> List[WorkerStatus]:
    """Query live Celery worker nodes if Redis broker is reachable."""
    try:
        from app.services.code_execution_service import is_redis_available

        if not is_redis_available(timeout=0.25):
            return []
        from services.worker.celery_app import celery_app

        insp = celery_app.control.inspect(timeout=0.4)
        ping_res = insp.ping() or {}
        active_res = insp.active() or {}
        now = datetime.now(timezone.utc)
        workers: List[WorkerStatus] = []
        for worker_name in sorted(ping_res.keys()):
            active_tasks = active_res.get(worker_name) or []
            workers.append(
                WorkerStatus(
                    worker_id=str(worker_name),
                    status="active",
                    active_jobs=len(active_tasks),
                    last_heartbeat=now,
                )
            )
        return workers
    except Exception as exc:
        logger.debug("Celery worker inspection unavailable: %s", exc)
        return []


def _collect_memory_job_stats() -> tuple[int, int, int]:
    """Return ``(queued, running, failed_24h)`` from live in-memory stores."""
    queued = 0
    running = 0
    failed = 0
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)

    try:
        from app.services.job_service import _JOBS_LOCK, _JOBS_STORE

        with _JOBS_LOCK:
            for job in _JOBS_STORE.values():
                st = str(job.status or "").upper()
                if st in ("QUEUED", "PENDING"):
                    queued += 1
                elif st == "RUNNING":
                    running += 1
                elif st == "FAILED":
                    created = job.created_at
                    if created is not None:
                        if created.tzinfo is None:
                            created = created.replace(tzinfo=timezone.utc)
                        if created >= cutoff:
                            failed += 1
                    else:
                        failed += 1
    except Exception as exc:
        logger.debug("In-memory job store inspection skipped: %s", exc)

    try:
        from app.services.code_execution_service import _EXECUTIONS

        for rec in list(_EXECUTIONS.values()):
            st = str(rec.status or "").lower()
            if st == "queued":
                queued += 1
            elif st == "running":
                running += 1
            elif st in ("failed", "timed_out", "out_of_memory"):
                failed += 1
    except Exception as exc:
        logger.debug("In-memory execution store inspection skipped: %s", exc)

    return queued, running, failed


def get_operations_dashboard() -> OperationsDashboard:
    """Return live operations dashboard stats from Celery + in-memory stores."""
    workers = _inspect_live_celery_workers()
    active_workers = sum(1 for w in workers if w.status == "active")
    queued, running, failed_24h = _collect_memory_job_stats()
    return OperationsDashboard(
        total_workers=len(workers),
        active_workers=active_workers,
        queued_jobs=queued,
        running_jobs=running,
        failed_jobs_24h=failed_24h,
    )


async def get_operations_dashboard_live(db: AsyncSession) -> OperationsDashboard:
    """Return live operations dashboard metrics combining PostgreSQL + workers."""
    workers = _inspect_live_celery_workers()
    active_workers = sum(1 for w in workers if w.status == "active")
    mem_queued, mem_running, mem_failed = _collect_memory_job_stats()

    db_queued = 0
    db_running = 0
    db_failed = 0
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        db_queued = int(
            (await db.scalar(select(func.count()).select_from(Job).where(Job.status.in_(["QUEUED", "PENDING"])))) or 0
        )
        db_running = int(
            (await db.scalar(select(func.count()).select_from(Job).where(Job.status == "RUNNING"))) or 0
        )
        db_failed = int(
            (
                await db.scalar(
                    select(func.count())
                    .select_from(Job)
                    .where(Job.status == "FAILED", Job.created_at >= cutoff)
                )
            )
            or 0
        )
    except Exception as exc:
        logger.debug("DB job count query failed, falling back to memory stats: %s", exc)

    return OperationsDashboard(
        total_workers=len(workers),
        active_workers=active_workers,
        queued_jobs=max(db_queued, mem_queued),
        running_jobs=max(db_running, mem_running),
        failed_jobs_24h=max(db_failed, mem_failed),
    )


def list_active_workers() -> List[WorkerStatus]:
    """Return list of live Celery worker node states (empty when offline)."""
    return _inspect_live_celery_workers()


def get_running_jobs() -> List[Dict[str, Any]]:
    """Return running job summaries from live in-memory stores."""
    items: List[Dict[str, Any]] = []
    try:
        from app.services.job_service import _JOBS_LOCK, _JOBS_STORE

        with _JOBS_LOCK:
            for job_id, job in _JOBS_STORE.items():
                if str(job.status or "").upper() == "RUNNING":
                    items.append(
                        {
                            "job_id": str(job_id),
                            "status": "running",
                            "kind": "training",
                            "algorithm": job.algorithm,
                        }
                    )
    except Exception:
        pass
    try:
        from app.services.code_execution_service import _EXECUTIONS

        for exec_id, rec in list(_EXECUTIONS.items()):
            if str(rec.status or "").lower() == "running":
                items.append(
                    {
                        "job_id": str(exec_id),
                        "status": "running",
                        "kind": "code_execution",
                        "filename": rec.filename,
                    }
                )
    except Exception:
        pass
    return items


async def get_running_jobs_live(db: AsyncSession) -> List[Dict[str, Any]]:
    """Return running jobs from PostgreSQL and active in-memory stores."""
    seen: set[str] = set()
    items = get_running_jobs()
    for row in items:
        seen.add(str(row.get("job_id")))
    try:
        rows = (
            await db.execute(
                select(Job).where(Job.status == "RUNNING").order_by(desc(Job.created_at)).limit(50)
            )
        ).scalars().all()
        for job in rows:
            jid = str(job.id)
            if jid not in seen:
                items.append(
                    {
                        "job_id": jid,
                        "status": "running",
                        "kind": "training",
                        "algorithm": job.algorithm,
                    }
                )
                seen.add(jid)
    except Exception as exc:
        logger.debug("Running jobs DB lookup skipped: %s", exc)
    return items


def get_failed_jobs() -> List[Dict[str, Any]]:
    """Return failed job summaries from live in-memory stores."""
    items: List[Dict[str, Any]] = []
    try:
        from app.services.job_service import _JOBS_LOCK, _JOBS_STORE

        with _JOBS_LOCK:
            for job_id, job in _JOBS_STORE.items():
                if str(job.status or "").upper() == "FAILED":
                    items.append(
                        {
                            "job_id": str(job_id),
                            "status": "failed",
                            "kind": "training",
                            "algorithm": job.algorithm,
                            "error": job.error_message,
                        }
                    )
    except Exception:
        pass
    try:
        from app.services.code_execution_service import _EXECUTIONS

        for exec_id, rec in list(_EXECUTIONS.items()):
            if str(rec.status or "").lower() in ("failed", "timed_out", "out_of_memory"):
                items.append(
                    {
                        "job_id": str(exec_id),
                        "status": rec.status,
                        "kind": "code_execution",
                        "filename": rec.filename,
                        "error": rec.error,
                    }
                )
    except Exception:
        pass
    return items


async def get_failed_jobs_live(db: AsyncSession) -> List[Dict[str, Any]]:
    """Return recently failed jobs from PostgreSQL and active in-memory stores."""
    seen: set[str] = set()
    items = get_failed_jobs()
    for row in items:
        seen.add(str(row.get("job_id")))
    try:
        rows = (
            await db.execute(
                select(Job).where(Job.status == "FAILED").order_by(desc(Job.created_at)).limit(50)
            )
        ).scalars().all()
        for job in rows:
            jid = str(job.id)
            if jid not in seen:
                items.append(
                    {
                        "job_id": jid,
                        "status": "failed",
                        "kind": "training",
                        "algorithm": job.algorithm,
                        "error": job.error_message,
                    }
                )
                seen.add(jid)
    except Exception as exc:
        logger.debug("Failed jobs DB lookup skipped: %s", exc)
    return items


def _signal_job(job_id: str, action: str) -> None:
    """Write an atomic job signal file — append-only, does not mutate job store."""
    ensure_dir(_storage.OPERATIONS_DIR)
    safe_job_id = validate_safe_id(job_id, "job_id", raise_http=False)
    safe_action = validate_safe_id(action, "action", raise_http=False)
    signal_id = uuid4().hex[:8]
    path = str(resolve_safe_path(_storage.OPERATIONS_DIR, f"{safe_job_id}_{safe_action}_{signal_id}.json", raise_http=False))
    payload = json.dumps(
        {"job_id": job_id, "action": action, "timestamp": datetime.now(timezone.utc).isoformat()}
    )
    atomic_write(path, payload, "operations")


def cancel_job(job_id: str) -> None:
    """Issue a cancel signal for a job."""
    _signal_job(job_id, "cancel")


def retry_job(job_id: str) -> None:
    """Issue a retry signal for a job."""
    _signal_job(job_id, "retry")
