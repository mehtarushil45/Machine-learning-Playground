"""Job Management Service.

Handles ML Job creation, status transition, stage progress tracking,
asynchronous scikit-learn model training execution, cancellation, retries,
and soft-deletion using PostgreSQL database via SQLAlchemy async sessions.

Preserves in-memory store for test compatibility and telemetry fallback.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import os
import socket
import threading
from typing import Any, Callable, Coroutine, Dict, List, Optional, cast
import uuid

import pandas as pd

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.ml.algorithm_factory import (
    ALGORITHM_REGISTRY,
    AlgorithmTaskMismatchError,
    get_algorithm,
)
from app.ml.dataset_loader import (
    DatasetValidationError,
    find_dataset_path,
    read_dataset_header,
)
from app.ml.problem_detector import (
    ProblemType,
    detect_problem_type_from_series,
)
from app.models.job import Job
from app.models.recommendation import RecommendationJob
from app.schemas.job import (
    JobCancelResponse,
    JobListResponse,
    JobProgressResponse,
    JobResponse,
    JobRetryResponse,
    JobStatusEnum,
    TrainingRequest,
)

logger = logging.getLogger("apex_job_service")

# In-memory store — preserved for test compatibility & fast lookup
_JOBS_STORE: Dict[str, JobResponse] = {}
_JOBS_LOCK = threading.RLock()
_TERMINAL_JOB_STATUSES = frozenset({
    JobStatusEnum.COMPLETED.value,
    JobStatusEnum.FAILED.value,
    JobStatusEnum.CANCELLED.value,
})


async def _resolve_dataset_uuid(
    db: AsyncSession, dataset_id: Optional[str]
) -> Optional[uuid.UUID]:
    """Return existing Dataset.id UUID if valid and present in DB, else None."""
    if not dataset_id:
        return None
    try:
        candidate_ds_uuid = uuid.UUID(str(dataset_id))
        from app.models.dataset import Dataset as DatasetModel
        d_check = await db.execute(select(DatasetModel.id).where(DatasetModel.id == candidate_ds_uuid))
        if d_check.scalar_one_or_none() is not None:
            return candidate_ds_uuid
    except Exception:
        pass
    return None


def _validate_dataset_schema_and_features(request: TrainingRequest) -> List[str]:
    """Validate target and feature columns using only the CSV header (nrows=0) without loading full data."""
    try:
        header = read_dataset_header(request.dataset_id)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset '{request.dataset_id}' not found.",
        ) from exc
    except DatasetValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    if request.target_column not in header:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Target column '{request.target_column}' does not exist in dataset '{request.dataset_id}'. Available columns: {header}",
        )

    # Strategy: 'all' -> resolve all non-target columns server-side
    if request.feature_selection == "all" and (not request.feature_columns or request.feature_columns == []):
        resolved_features = [c for c in header if c != request.target_column]
        if not resolved_features:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Dataset '{request.dataset_id}' has no usable feature columns after removing target '{request.target_column}'.",
            )
        request.feature_columns = resolved_features
    else:
        if not request.feature_columns or len(request.feature_columns) == 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Feature columns list cannot be empty.",
            )

        if request.target_column in request.feature_columns:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Target column '{request.target_column}' cannot be included inside feature columns.",
            )

        if len(request.feature_columns) != len(set(request.feature_columns)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Feature columns list contains duplicate names.",
            )

        missing_features = [c for c in request.feature_columns if c not in header]
        if missing_features:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Requested feature column(s) not found in dataset '{request.dataset_id}': {missing_features}. Available columns: {header}",
            )

    return request.feature_columns


def _validate_algorithm_target_compatibility(request: TrainingRequest) -> str:
    """Verify algorithm compatibility by inspecting target column sample (<=50 rows) using authoritative ProblemType detector."""
    _validate_dataset_schema_and_features(request)

    algo_def = ALGORITHM_REGISTRY.get(request.algorithm)
    if not algo_def:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown algorithm '{request.algorithm}'. Select a valid algorithm.",
        )

    # Read lightweight sample of target column only
    try:
        try:
            file_path = find_dataset_path(request.dataset_id)
            sample_df = pd.read_csv(file_path, usecols=[request.target_column], nrows=50)
        except Exception:
            from services.worker.core.dataset_loader import load_dataset_dataframe
            full_df = load_dataset_dataframe(request.dataset_id)
            sample_df = full_df[[request.target_column]].head(50)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unable to read dataset sample for validation: {exc}",
        ) from exc

    target_series = pd.Series(sample_df[request.target_column]).dropna()
    is_numeric = pd.api.types.is_numeric_dtype(target_series)
    n_unique = target_series.nunique()

    # If user selected a regression algorithm and target is numeric with variation, allow regression:
    if algo_def.task_type == "regression":
        if not is_numeric:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Target column '{request.target_column}' is non-numeric ({target_series.dtype}), but '{algo_def.display_name}' requires numeric continuous values for regression.",
            )
        if n_unique <= 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Target column '{request.target_column}' has only {n_unique} unique value. Regression requires a target with variation.",
            )
        if n_unique == 2:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"'{algo_def.display_name}' is a regression algorithm, but the selected target '{request.target_column}' requires classification. Choose a compatible algorithm.",
            )
        task_type = "regression"
    else:
        # User selected a classification algorithm
        detected_problem: ProblemType = detect_problem_type_from_series(target_series)
        task_type = detected_problem.to_task_type()
        if task_type == "regression" and not is_numeric:
            task_type = "classification"

    try:
        get_algorithm(request.algorithm, task_type=task_type, random_state=request.random_seed or 42)
    except AlgorithmTaskMismatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    return algo_def.display_name


async def _validate_recommendation_provenance(
    request: TrainingRequest,
    *,
    organisation_id: str | None,
    db: AsyncSession | None,
) -> None:
    """Verify recommendation_job_id and selection_source provenance."""
    if not request.recommendation_job_id:
        if request.selection_source == "recommended":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="selection_source='recommended' requires a valid recommendation_job_id.",
            )
        return

    # recommendation_job_id is provided
    try:
        rec_uuid = uuid.UUID(request.recommendation_job_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid recommendation_job_id '{request.recommendation_job_id}' format (must be UUID).",
        )

    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database session unavailable to verify recommendation provenance.",
        )

    stmt = select(RecommendationJob).where(RecommendationJob.id == rec_uuid)
    if organisation_id:
        try:
            org_uuid = uuid.UUID(organisation_id)
            stmt = stmt.where(RecommendationJob.organisation_id == org_uuid)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid organisation_id format (must be UUID).",
            ) from exc

    result = await db.execute(stmt)
    rec_job = result.scalar_one_or_none()

    if not rec_job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Recommendation job '{request.recommendation_job_id}' not found in organisation scope.",
        )

    # Verify dataset match
    if str(rec_job.dataset_id) != request.dataset_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Recommendation job '{request.recommendation_job_id}' was generated for dataset '{rec_job.dataset_id}', not '{request.dataset_id}'.",
        )

    # Provenance check for 'recommended'
    if request.selection_source == "recommended":
        status_val = str(getattr(rec_job.status, "value", rec_job.status))
        if status_val != "COMPLETED":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Cannot claim selection_source='recommended': recommendation job status is '{status_val}', not 'COMPLETED'.",
            )

        rec_algo_id = (
            rec_job.recommendation.get("algorithm_id")
            if isinstance(rec_job.recommendation, dict)
            else None
        )
        if not rec_algo_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Recommendation job completed without a clear winning algorithm. Set selection_source='manual' to proceed with training.",
            )

        if request.algorithm != rec_algo_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Algorithm '{request.algorithm}' does not match recommended algorithm '{rec_algo_id}'. "
                    "Set selection_source='manual' for user overrides."
                ),
            )

        snapshot_target = (
            rec_job.request_config.get("target_column")
            if isinstance(rec_job.request_config, dict)
            else None
        )
        if snapshot_target and request.target_column != snapshot_target:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Target column '{request.target_column}' does not match recommendation snapshot '{snapshot_target}' (stale recommendation).",
            )

        # Verify feature columns match snapshot
        snapshot_features = (
            rec_job.request_config.get("feature_columns")
            if isinstance(rec_job.request_config, dict)
            else None
        )
        if snapshot_features and set(request.feature_columns) != set(snapshot_features):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Feature columns list does not match recommendation snapshot (stale recommendation). Re-run benchmark or use selection_source='manual'.",
            )


def is_redis_available(host: str | None = None, port: int | None = None, timeout: float = 0.5) -> bool:
    """Quick socket check to verify if Redis broker is active."""
    if os.environ.get("USE_CELERY", "").lower() in ("false", "0", "no"):
        return False
    try:
        if host is None or port is None:
            from urllib.parse import urlparse
            from app.config import settings
            parsed = urlparse(settings.redis_url)
            host = host or parsed.hostname or "localhost"
            port = port or parsed.port or 6379
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def job_to_response(job: Job) -> JobResponse:
    """Map ORM Job instance to Pydantic JobResponse schema."""
    meta = dict(job.job_metadata or {})
    if str(getattr(job.status, "value", job.status)) == "COMPLETED" and not meta.get("model_id"):
        meta["model_id"] = f"model-{str(job.id)[:8]}"
    return JobResponse(
        job_id=str(job.id),
        dataset_id=str(job.dataset_id) if job.dataset_id is not None else "",
        status=job.status,
        created_at=job.created_at,
        updated_at=job.updated_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        cancelled_at=job.cancelled_at,
        job_type=job.job_type,
        algorithm=job.algorithm or "",
        target_column=job.target_column or "",
        feature_columns=job.feature_columns or [],
        progress=job.progress,
        current_stage=job.current_stage,
        message=job.message,
        estimated_seconds=job.estimated_seconds,
        worker_id=job.worker_id,
        error_message=job.error_message,
        retry_count=job.retry_count,
        owner_id=job.owner_id,
        metadata=meta,
    )


def _assert_owner(job: JobResponse | Job, user_id: str) -> None:
    """Raise HTTP 403 if *user_id* is not the job owner."""
    owner = job.owner_id if isinstance(job, JobResponse) else job.owner_id
    if owner != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this job.",
        )


def update_job_state(
    job_id: str,
    status_val: str,
    pct: float,
    stage_name: str,
    message: str,
    estimated_seconds: float = 0.0,
    error_msg: Optional[str] = None,
    metadata_update: Optional[Dict[str, Any]] = None,
) -> None:
    """Write live progress update into PostgreSQL DB and in-memory _JOBS_STORE."""
    # 1. In-memory update (protected by lock; never overwrite terminal state)
    try:
        with _JOBS_LOCK:
            if job_id in _JOBS_STORE:
                current_job = _JOBS_STORE[job_id]
                if current_job.status not in _TERMINAL_JOB_STATUSES:
                    now = datetime.now(timezone.utc)
                    new_meta = dict(current_job.metadata)
                    if metadata_update:
                        new_meta.update(metadata_update)

                    started_val = current_job.started_at
                    if started_val is None and status_val == JobStatusEnum.RUNNING.value:
                        started_val = now

                    updated_job = current_job.model_copy(
                        update={
                            "status": status_val,
                            "progress": pct,
                            "current_stage": stage_name,
                            "message": message,
                            "estimated_seconds": estimated_seconds,
                            "error_message": error_msg,
                            "started_at": started_val,
                            "updated_at": now,
                            "completed_at": (
                                now if status_val == JobStatusEnum.COMPLETED.value else current_job.completed_at
                            ),
                            "metadata": new_meta,
                        }
                    )
                    _JOBS_STORE[job_id] = updated_job
    except Exception as exc:
        logger.warning("In-memory job state update failed for %s: %s", job_id, exc)

    # 2. Database update
    async def _async_db_update():
        session = None
        try:
            try:
                job_uuid = uuid.UUID(job_id)
            except ValueError:
                return

            session = AsyncSessionLocal()
            stmt = select(Job).where(Job.id == job_uuid, Job.is_deleted == False)  # noqa: E712
            res = await session.execute(stmt)
            db_job = res.scalar_one_or_none()
            if db_job and db_job.status not in _TERMINAL_JOB_STATUSES:
                now = datetime.now(timezone.utc)
                values: Dict[str, Any] = {
                    "status": status_val,
                    "progress": pct,
                    "current_stage": stage_name,
                    "message": message,
                    "estimated_seconds": estimated_seconds,
                    "updated_at": now,
                }
                if error_msg is not None:
                    values["error_message"] = error_msg
                if status_val == JobStatusEnum.RUNNING.value and db_job.started_at is None:
                    values["started_at"] = now
                if status_val == JobStatusEnum.COMPLETED.value:
                    values["completed_at"] = now
                if metadata_update:
                    current_meta = dict(db_job.job_metadata or {})
                    current_meta.update(metadata_update)
                    values["job_metadata"] = current_meta

                upd_stmt = (
                    update(Job)
                    .where(
                        Job.id == job_uuid,
                        Job.is_deleted == False,  # noqa: E712
                        Job.status.notin_(list(_TERMINAL_JOB_STATUSES)),
                    )
                    .values(**values)
                )
                await session.execute(upd_stmt)
                await session.commit()
        except Exception as err:
            logger.warning("DB job state update failed for %s: %s", job_id, err)
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception:
                    pass

    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            loop.create_task(_async_db_update())
            return
    except RuntimeError:
        pass

    try:
        asyncio.run(_async_db_update())
    except Exception as exc:
        logger.warning("Failed to run DB update for %s: %s", job_id, exc)


class JobService:
    """Enterprise ML Job Orchestration & Service Layer using SQLAlchemy Async Sessions."""

    def __init__(self, runner: Optional[Callable[[str, Dict[str, Any]], Coroutine[Any, Any, None]]] = None) -> None:
        """Initialize JobService with optional runner callable for dependency injection."""
        self._runner = runner

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    async def create_job(
        self,
        request: TrainingRequest,
        *,
        user_id: str,
        organisation_id: str | None = None,
        db: AsyncSession | None = None,
    ) -> JobResponse:
        """Create and queue a new Machine Learning training job."""
        return await self._create_job_impl(db, request, user_id=user_id, organisation_id=organisation_id)

    async def _create_job_impl(
        self,
        db: AsyncSession | None,
        request: TrainingRequest,
        *,
        user_id: str,
        organisation_id: str | None = None,
    ) -> JobResponse:
        # Validate schema and algorithm target compatibility
        algorithm_display_name = _validate_algorithm_target_compatibility(request)

        # Validate recommendation provenance if provided
        await _validate_recommendation_provenance(
            request,
            organisation_id=organisation_id,
            db=db,
        )

        job_uuid = uuid.uuid4()
        job_id = str(job_uuid)
        now = datetime.now(timezone.utc)

        config: Dict[str, Any] = {
            "dataset_id": request.dataset_id,
            "target_column": request.target_column,
            "feature_columns": request.feature_columns,
            "algorithm": request.algorithm,
            "scaler": getattr(request, "scaler", "standard_scaler") or "standard_scaler",
            "imputer": getattr(request, "imputer", "median") or "median",
            "train_test_split": getattr(request, "train_test_split", 0.8),
            "random_seed": getattr(request, "random_seed", 42),
            "cross_validation": getattr(request, "cross_validation", 5),
            "cv_n_splits": getattr(request, "cv_n_splits", None) or getattr(request, "cross_validation", 5),
            "normalization": getattr(request, "normalization", True),
            "feature_selection": getattr(request, "feature_selection", "all"),
            "class_weight": getattr(request, "class_weight", "balanced"),
            "notes": getattr(request, "notes", ""),
            "recommendation_job_id": getattr(request, "recommendation_job_id", None),
            "selection_source": getattr(request, "selection_source", "default"),
            "created_at": now.isoformat(),
        }

        job_resp = JobResponse(
            job_id=job_id,
            dataset_id=request.dataset_id,
            status=JobStatusEnum.QUEUED.value,
            created_at=now,
            updated_at=now,
            started_at=None,
            job_type="training",
            algorithm=algorithm_display_name,
            target_column=request.target_column,
            feature_columns=request.feature_columns,
            progress=0.0,
            current_stage="Queued in orchestration queue",
            message=f"Training job initialized for dataset '{request.dataset_id}'.",
            estimated_seconds=10.0,
            worker_id=f"worker-{uuid.uuid4().hex[:8]}",
            retry_count=0,
            owner_id=user_id,
            metadata=config,
        )
        with _JOBS_LOCK:
            _JOBS_STORE[job_id] = job_resp

        if db is not None:
            user_uuid = None
            try:
                candidate_user_uuid = uuid.UUID(user_id)
                from app.models.user import User as UserModel
                u_check = await db.execute(select(UserModel.id).where(UserModel.id == candidate_user_uuid))
                if u_check.scalar_one_or_none() is not None:
                    user_uuid = candidate_user_uuid
            except Exception:
                user_uuid = None

            try:
                dataset_uuid = await _resolve_dataset_uuid(db, request.dataset_id)

                db_job = Job(
                    id=job_uuid,
                    user_id=user_uuid,
                    owner_id=user_id,
                    dataset_id=dataset_uuid,
                    status=JobStatusEnum.QUEUED.value,
                    job_type="training",
                    algorithm=algorithm_display_name,
                    target_column=request.target_column,
                    feature_columns=request.feature_columns,
                    job_metadata=config,
                    created_at=now,
                    updated_at=now,
                )
                db.add(db_job)
                await db.commit()
                await db.refresh(db_job)
                job_resp = job_to_response(db_job)
                with _JOBS_LOCK:
                    _JOBS_STORE[job_id] = job_resp
                logger.info("Job %s persisted to PostgreSQL DB.", job_id)
            except HTTPException:
                raise
            except Exception as db_exc:
                logger.warning("DB insert failed (using in-memory store): %s", db_exc)

        await self._dispatch_job_execution(job_id, config)
        return job_resp

    # ------------------------------------------------------------------
    # Internal dispatch
    # ------------------------------------------------------------------

    async def _dispatch_job_execution(self, job_id: str, config: Dict[str, Any]) -> None:
        """Dispatch to injected runner, Celery worker (if Redis is live), or lazy-imported async ML engine."""
        if self._runner is not None:
            asyncio.create_task(self._runner(job_id, config))
            logger.info("Dispatched job %s to injected runner.", job_id)
            return

        if is_redis_available():
            try:
                from services.worker.tasks.training_task import execute_ml_training_job

                cast(Any, execute_ml_training_job).delay(job_id, config)
                logger.info("Dispatched job %s to Celery worker.", job_id)
                return
            except Exception as exc:
                logger.warning("Celery dispatch failed: %s. Falling back to async engine.", exc)

        # LAZY IMPORT: Deferred inside function body to eliminate top-level circular import with engine.py
        from app.ml.engine import execute_ml_training_pipeline_async

        asyncio.create_task(execute_ml_training_pipeline_async(job_id, config))
        logger.info("Dispatched job %s to async ML training engine.", job_id)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def list_jobs(
        self,
        *,
        user_id: str,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> JobListResponse:
        """Return paginated jobs belonging to *user_id*, newest first."""
        return await self._list_jobs_impl(db, user_id=user_id, skip=skip, limit=limit)

    async def _list_jobs_impl(
        self,
        db: AsyncSession | None,
        *,
        user_id: str,
        skip: int = 0,
        limit: int = 50,
    ) -> JobListResponse:
        job_list: List[JobResponse] = []
        db_job_ids = set()

        if db is not None:
            try:
                stmt = (
                    select(Job)
                    .where(Job.owner_id == user_id, Job.is_deleted == False)  # noqa: E712
                    .order_by(Job.created_at.desc())
                )
                res = await db.execute(stmt)
                db_jobs = res.scalars().all()
                job_list = [job_to_response(j) for j in db_jobs]
                db_job_ids = {j.job_id for j in job_list}
            except HTTPException:
                raise
            except Exception as db_exc:
                logger.warning("DB list jobs failed (using in-memory store): %s", db_exc)

        # Include any memory-only jobs from _JOBS_STORE for caller
        for j in _JOBS_STORE.values():
            if j.owner_id == user_id and j.job_id not in db_job_ids:
                job_list.append(j)

        job_list.sort(key=lambda j: j.created_at, reverse=True)
        paginated = job_list[skip : skip + limit]

        return JobListResponse(total=len(job_list), jobs=paginated)

    async def get_job(
        self,
        job_id: str,
        *,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> JobResponse:
        """Retrieve complete job details by Job ID."""
        return await self._get_job_impl(db, job_id, user_id=user_id)

    async def _get_job_impl(
        self,
        db: AsyncSession | None,
        job_id: str,
        *,
        user_id: str,
    ) -> JobResponse:
        db_job = None
        if db is not None:
            try:
                job_uuid = uuid.UUID(job_id)
                stmt = select(Job).where(Job.id == job_uuid, Job.is_deleted == False)  # noqa: E712
                res = await db.execute(stmt)
                db_job = res.scalar_one_or_none()
            except HTTPException:
                raise
            except (ValueError, Exception) as db_exc:
                logger.warning("DB get_job lookup failed for %s: %s", job_id, db_exc)
        else:
            try:
                job_uuid = uuid.UUID(job_id)
                async with AsyncSessionLocal() as session:
                    stmt = select(Job).where(Job.id == job_uuid, Job.is_deleted == False)  # noqa: E712
                    res = await session.execute(stmt)
                    db_job = res.scalar_one_or_none()
            except HTTPException:
                raise
            except (ValueError, Exception) as db_exc:
                logger.warning("AsyncSessionLocal get_job lookup failed for %s: %s", job_id, db_exc)

        if db_job is not None:
            _assert_owner(db_job, user_id)
            resp = job_to_response(db_job)
            _JOBS_STORE[job_id] = resp
            return resp

        # Fallback to _JOBS_STORE
        in_mem_job = _JOBS_STORE.get(job_id)
        if in_mem_job is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"ML Job with ID '{job_id}' not found.",
            )
        _assert_owner(in_mem_job, user_id)
        return in_mem_job

    async def get_job_progress(
        self,
        job_id: str,
        *,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> JobProgressResponse:
        """Return live progress telemetry for a specific Job ID."""
        job = await self.get_job(job_id, user_id=user_id, db=db)
        return JobProgressResponse(
            job_id=job.job_id,
            status=job.status,
            progress=job.progress,
            current_stage=job.current_stage,
            message=job.message,
            estimated_seconds_remaining=job.estimated_seconds,
        )

    # ------------------------------------------------------------------
    # Mutate
    # ------------------------------------------------------------------

    async def cancel_job(
        self,
        job_id: str,
        *,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> JobCancelResponse:
        """Transition active job to CANCELLED state."""
        return await self._cancel_job_impl(db, job_id, user_id=user_id)

    async def _cancel_job_impl(
        self,
        db: AsyncSession | None,
        job_id: str,
        *,
        user_id: str,
    ) -> JobCancelResponse:
        job = await self._get_job_impl(db, job_id, user_id=user_id)

        if job.status in (
            JobStatusEnum.COMPLETED.value,
            JobStatusEnum.FAILED.value,
            JobStatusEnum.CANCELLED.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot cancel job '{job_id}' in terminal state '{job.status}'.",
            )

        now = datetime.now(timezone.utc)
        if db is not None:
            try:
                job_uuid = uuid.UUID(job_id)
                stmt = select(Job).where(Job.id == job_uuid)
                res = await db.execute(stmt)
                db_job = res.scalar_one_or_none()
                if db_job:
                    db_job.status = JobStatusEnum.CANCELLED.value
                    db_job.current_stage = "Job execution cancelled by user"
                    db_job.message = "Job cancelled prior to completion."
                    db_job.cancelled_at = now
                    db_job.updated_at = now
                    await db.commit()
            except HTTPException:
                raise
            except Exception as db_exc:
                logger.warning("DB cancel_job update failed for %s: %s", job_id, db_exc)

        with _JOBS_LOCK:
            if job_id in _JOBS_STORE:
                _JOBS_STORE[job_id] = _JOBS_STORE[job_id].model_copy(
                    update={
                        "status": JobStatusEnum.CANCELLED.value,
                        "current_stage": "Job execution cancelled by user",
                        "message": "Job cancelled prior to completion.",
                        "cancelled_at": now,
                        "updated_at": now,
                    }
                )

        # Best-effort cross-process cancellation signal in Redis for Celery workers
        if is_redis_available():
            try:
                import redis
                from app.config import settings
                r_url = getattr(settings, "redis_url", None) or os.getenv("REDIS_URL", "redis://localhost:6379/0")
                r = redis.from_url(r_url, decode_responses=True, socket_timeout=1.5)
                try:
                    r.set(f"mlpg:job:cancel:{job_id}", "1", ex=3600)
                finally:
                    try:
                        r.close()
                    except Exception:
                        pass
            except Exception as redis_exc:
                logger.debug("Redis cancel signal failed for %s: %s", job_id, redis_exc)

        logger.info("Job %s cancelled by user %s.", job_id, user_id)
        return JobCancelResponse(
            job_id=job_id,
            status=JobStatusEnum.CANCELLED.value,
            cancelled_at=now,
            message="Training job was cancelled successfully.",
        )

    async def retry_job(
        self,
        job_id: str,
        *,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> JobRetryResponse:
        """Create a new job retry run linked to original job configuration."""
        return await self._retry_job_impl(db, job_id, user_id=user_id)

    async def _retry_job_impl(
        self,
        db: AsyncSession | None,
        job_id: str,
        *,
        user_id: str,
    ) -> JobRetryResponse:
        original_job = await self._get_job_impl(db, job_id, user_id=user_id)
        new_job_uuid = uuid.uuid4()
        new_job_id = str(new_job_uuid)
        now = datetime.now(timezone.utc)

        new_retry_count = original_job.retry_count + 1
        config = dict(original_job.metadata)

        retried_job = JobResponse(
            job_id=new_job_id,
            dataset_id=original_job.dataset_id,
            status=JobStatusEnum.QUEUED.value,
            created_at=now,
            updated_at=now,
            started_at=now,
            job_type=original_job.job_type,
            algorithm=original_job.algorithm,
            target_column=original_job.target_column,
            feature_columns=original_job.feature_columns,
            progress=0.0,
            current_stage="Retrying training execution",
            message=f"Retry #{new_retry_count} created from original job '{job_id}'.",
            estimated_seconds=10.0,
            worker_id=f"worker-{uuid.uuid4().hex[:8]}",
            retry_count=new_retry_count,
            owner_id=original_job.owner_id,
            metadata=config,
        )

        with _JOBS_LOCK:
            _JOBS_STORE[new_job_id] = retried_job

        if db is not None:
            user_uuid = None
            try:
                user_uuid = uuid.UUID(user_id)
            except ValueError:
                pass

            try:
                dataset_uuid = await _resolve_dataset_uuid(db, original_job.dataset_id)
                db_job = Job(
                    id=new_job_uuid,
                    dataset_id=dataset_uuid,
                    status=JobStatusEnum.QUEUED.value,
                    created_at=now,
                    updated_at=now,
                    started_at=None,
                    job_type=original_job.job_type,
                    algorithm=original_job.algorithm,
                    target_column=original_job.target_column,
                    feature_columns=original_job.feature_columns,
                    progress=0.0,
                    current_stage="Retrying training execution",
                    message=f"Retry #{new_retry_count} created from original job '{job_id}'.",
                    estimated_seconds=10.0,
                    worker_id=retried_job.worker_id,
                    retry_count=new_retry_count,
                    owner_id=original_job.owner_id,
                    job_metadata=config,
                    user_id=user_uuid,
                    is_deleted=False,
                )
                db.add(db_job)
                await db.commit()
                await db.refresh(db_job)
                retried_job = job_to_response(db_job)
                with _JOBS_LOCK:
                    _JOBS_STORE[new_job_id] = retried_job
            except HTTPException:
                raise
            except Exception as db_exc:
                try:
                    await db.rollback()
                except Exception:
                    pass
                logger.warning("DB retry_job insert failed: %s", db_exc)

        logger.info(
            "Job %s retried as %s by user %s (attempt #%d).",
            job_id, new_job_id, user_id, new_retry_count,
        )

        await self._dispatch_job_execution(new_job_id, config)

        return JobRetryResponse(
            original_job_id=job_id,
            new_job_id=new_job_id,
            status=JobStatusEnum.QUEUED.value,
            retry_count=new_retry_count,
            message=f"Successfully queued job retry #{new_retry_count}.",
        )

    async def delete_job(
        self,
        job_id: str,
        *,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Soft delete a job entity without purging database history."""
        return await self._delete_job_impl(db, job_id, user_id=user_id)

    async def _delete_job_impl(
        self,
        db: AsyncSession | None,
        job_id: str,
        *,
        user_id: str,
    ) -> dict[str, str]:
        await self._get_job_impl(db, job_id, user_id=user_id)
        if db is not None:
            try:
                job_uuid = uuid.UUID(job_id)
                stmt = select(Job).where(Job.id == job_uuid)
                res = await db.execute(stmt)
                db_job = res.scalar_one_or_none()
                if db_job:
                    db_job.is_deleted = True
                    await db.commit()
            except HTTPException:
                raise
            except Exception as db_exc:
                logger.warning("DB delete_job failed for %s: %s", job_id, db_exc)

        _JOBS_STORE.pop(job_id, None)
        logger.info("Job %s soft-deleted by user %s.", job_id, user_id)
        return {"message": f"Job '{job_id}' soft deleted successfully."}


# Singleton service instance
job_service = JobService()
