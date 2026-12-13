"""Experiments and Models REST Router — Sprint 5A Part 6.

Provides all experiment lifecycle and model lifecycle endpoints.

All endpoints are mounted under /api/v1 via main.py.

Endpoints:
  GET    /experiments                    — list/filter experiments
  GET    /experiments/{id}               — get full experiment record
  DELETE /experiments/{id}               — delete an experiment
  GET    /models                         — list models with filters
  GET    /models/leaderboard             — ranked model leaderboard
  GET    /models/compare                 — compare experiments or models
  GET    /models/{id}                    — get full model metadata
  POST   /models/{id}/promote            — promote a model to ACTIVE
  POST   /models/{id}/archive            — archive a model
  POST   /models/{id}/restore            — restore an ARCHIVED model

Design decisions:
- All endpoints require a valid JWT token via CurrentUser dependency.
- All mutation endpoints return the updated metadata dict so the
  client has an immediate consistent view without a follow-up GET.
- /models/leaderboard and /models/compare are placed BEFORE
  /models/{id} to avoid FastAPI routing conflicts with path params.
- Error responses follow HTTPException with appropriate status codes
  so the frontend can display meaningful error messages.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.ml.artifact_manager import (
    cleanup_orphaned_artifacts,
    list_artifacts,
    validate_artifact,
)
from app.ml.comparison_engine import compare_experiments, compare_models
from app.ml.experiment_tracker import (
    delete_experiment,
    filter_experiments,
    get_experiment,
    list_by_algorithm,
    list_by_dataset,
    list_by_problem,
    list_experiments,
    list_recent,
    search_experiments,
    sort_experiments,
)
from app.ml.leaderboard import generate_leaderboard
from app.ml.model_registry import (
    archive_model,
    get_model_by_id,
    list_archived_models,
    list_models,
    promote_model,
    restore_model,
    demote_model,
)

from app.core.security import extract_role_value, validate_safe_id
from app.dependencies import AdminUser, CurrentUser, get_current_active_user
from app.ml.resource_ownership import get_ownership

router = APIRouter(tags=["Experiments & Models"], dependencies=[Depends(get_current_active_user)])


def _is_tenant_record_visible(record: Dict[str, Any], current_user: CurrentUser, resource_type: str = "experiment") -> bool:
    role_val = extract_role_value(getattr(current_user, "role", None)).lower()
    if role_val in ("platform_owner", "platform_admin"):
        return True
    caller_org = str(current_user.organisation_id)
    rec_org = record.get("organisation_id")
    if rec_org and str(rec_org) != caller_org:
        return False
    rid = record.get("experiment_id") or record.get("model_id")
    if rid:
        own = get_ownership(resource_type, str(rid))
        if own and own.get("org_id") and str(own["org_id"]) != caller_org:
            return False
    return True


# ===========================================================================
# EXPERIMENTS
# ===========================================================================

@router.get(
    "/experiments",
    summary="List and filter experiments",
    response_model=None,
)
async def list_experiments_endpoint(
    current_user: CurrentUser,
    status: Optional[str] = Query(None, description="Filter by status: running|completed|failed"),
    algorithm: Optional[str] = Query(None, description="Filter by algorithm (case-insensitive)"),
    dataset_id: Optional[str] = Query(None, description="Filter by dataset_id"),
    problem_type: Optional[str] = Query(None, description="Filter by problem type"),
    query: Optional[str] = Query(None, description="Full-text search across experiment fields"),
    sort_by: str = Query("started_at", description="Field to sort by"),
    ascending: bool = Query(False, description="Sort ascending if true"),
    limit: int = Query(50, ge=1, le=500, description="Page size"),
    offset: int = Query(0, ge=0, description="Page offset"),
) -> Dict[str, Any]:
    """List experiments with optional filtering, search and sorting."""
    if query:
        experiments = search_experiments(query)
    elif any([status, algorithm, dataset_id, problem_type]):
        experiments = filter_experiments(
            status=status,
            algorithm=algorithm,
            dataset_id=dataset_id,
            problem_type=problem_type,
            limit=500,
        )
    else:
        experiments = list_experiments(limit=500)

    experiments = [e for e in experiments if _is_tenant_record_visible(e, current_user, "experiment")]
    experiments = sort_experiments(experiments, sort_by=sort_by, ascending=ascending)
    page = experiments[offset: offset + limit]

    return {
        "total": len(experiments),
        "limit": limit,
        "offset": offset,
        "experiments": page,
    }


@router.get(
    "/experiments/{experiment_id}",
    summary="Get full experiment record",
    response_model=None,
)
async def get_experiment_endpoint(experiment_id: str, current_user: CurrentUser) -> Dict[str, Any]:
    """Return the complete experiment record including the training report."""
    validate_safe_id(experiment_id, label="experiment_id")
    exp = get_experiment(experiment_id)
    if exp is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Experiment '{experiment_id}' not found.",
        )
    if not _is_tenant_record_visible(exp, current_user, "experiment"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: experiment belongs to another organisation.",
        )
    return exp


@router.delete(
    "/experiments/{experiment_id}",
    summary="Delete an experiment",
    response_model=None,
)
async def delete_experiment_endpoint(experiment_id: str, current_user: CurrentUser) -> Dict[str, Any]:
    """Permanently delete an experiment directory (completed or failed only)."""
    validate_safe_id(experiment_id, label="experiment_id")
    role_val = extract_role_value(getattr(current_user, "role", None)).lower()
    if role_val in ("viewer", "learner"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{role_val}' does not have permission to delete experiments.",
        )
    exp = get_experiment(experiment_id)
    if exp is not None and not _is_tenant_record_visible(exp, current_user, "experiment"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: experiment belongs to another organisation.",
        )
    try:
        deleted = delete_experiment(experiment_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Experiment '{experiment_id}' not found.",
        )
    return {"deleted": True, "experiment_id": experiment_id}


# ===========================================================================
# MODELS — special routes BEFORE /{id} to avoid path param conflicts
# ===========================================================================

@router.get(
    "/models/leaderboard",
    summary="Get model performance leaderboard",
    response_model=None,
)
async def get_leaderboard(
    current_user: CurrentUser,
    metric: str = Query("accuracy", description="Ranking metric"),
    problem_type: Optional[str] = Query(None),
    algorithm: Optional[str] = Query(None),
    dataset_id: Optional[str] = Query(None),
    top_n: int = Query(20, ge=1, le=200),
    min_value: Optional[float] = Query(None),
    max_value: Optional[float] = Query(None),
    include_archived: bool = Query(False),
) -> Dict[str, Any]:
    """Return a ranked leaderboard of models by the specified metric."""
    result = generate_leaderboard(
        metric=metric,
        problem_type=problem_type,
        algorithm=algorithm,
        dataset_id=dataset_id,
        top_n=top_n,
        min_value=min_value,
        max_value=max_value,
        include_archived=include_archived,
    )
    if isinstance(result, dict) and isinstance(result.get("leaderboard"), list):
        result["leaderboard"] = [
            entry for entry in result["leaderboard"]
            if _is_tenant_record_visible(entry, current_user, "model")
        ]
    return result


@router.get(
    "/models/compare",
    summary="Compare experiments or models",
    response_model=None,
)
async def compare_endpoint(
    current_user: CurrentUser,
    experiment_ids: Optional[str] = Query(
        None,
        description="Comma-separated experiment IDs to compare",
    ),
    model_ids: Optional[str] = Query(
        None,
        description="Comma-separated model IDs to compare",
    ),
) -> Dict[str, Any]:
    """Compare multiple experiments or models across all metrics dimensions."""
    if experiment_ids:
        ids = [validate_safe_id(eid.strip(), label="experiment_id") for eid in experiment_ids.split(",") if eid.strip()]
        for eid in ids:
            exp = get_experiment(eid)
            if exp is not None and not _is_tenant_record_visible(exp, current_user, "experiment"):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied to requested experiment.")
        return compare_experiments(ids)
    if model_ids:
        ids = [validate_safe_id(mid.strip(), label="model_id") for mid in model_ids.split(",") if mid.strip()]
        for mid in ids:
            meta = get_model_by_id(mid)
            if meta is not None and not _is_tenant_record_visible(meta, current_user, "model"):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied to requested model.")
        return compare_models(ids)
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Provide either 'experiment_ids' or 'model_ids' query parameter.",
    )


# ===========================================================================
# MODELS — CRUD and lifecycle
# ===========================================================================

# ===========================================================================
# ARTIFACTS (bonus endpoints for artifact management)
# ===========================================================================

@router.get(
    "/artifacts",
    summary="List artifacts for a model or experiment",
    response_model=None,
)
async def list_artifacts_endpoint(
    current_user: CurrentUser,
    model_id: Optional[str] = Query(None),
    experiment_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    """List all artifacts present for a given model or experiment."""
    if model_id is None and experiment_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide either model_id or experiment_id.",
        )
    if model_id:
        validate_safe_id(model_id, label="model_id")
        meta = get_model_by_id(model_id)
        if meta is not None and not _is_tenant_record_visible(meta, current_user, "model"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    if experiment_id:
        validate_safe_id(experiment_id, label="experiment_id")
        exp = get_experiment(experiment_id)
        if exp is not None and not _is_tenant_record_visible(exp, current_user, "experiment"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    return list_artifacts(model_id=model_id, experiment_id=experiment_id)


@router.get(
    "/artifacts/validate",
    summary="Validate an artifact",
    response_model=None,
)
async def validate_artifact_endpoint(
    current_user: CurrentUser,
    artifact_type: str = Query(..., description="Artifact type to validate"),
    model_id: Optional[str] = Query(None),
    experiment_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    """Check that a specific artifact exists and is well-formed."""
    if model_id:
        validate_safe_id(model_id, label="model_id")
        meta = get_model_by_id(model_id)
        if meta is not None and not _is_tenant_record_visible(meta, current_user, "model"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    if experiment_id:
        validate_safe_id(experiment_id, label="experiment_id")
        exp = get_experiment(experiment_id)
        if exp is not None and not _is_tenant_record_visible(exp, current_user, "experiment"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    return validate_artifact(
        artifact_type=artifact_type,
        model_id=model_id,
        experiment_id=experiment_id,
    )


@router.post(
    "/artifacts/cleanup",
    summary="Cleanup orphaned artifacts",
    response_model=None,
)
async def cleanup_artifacts_endpoint(
    _: AdminUser,
    dry_run: bool = Query(True, description="If true, report only (no deletion)"),
) -> Dict[str, Any]:
    """Find and optionally delete orphaned artifact files (administrator only)."""
    return cleanup_orphaned_artifacts(dry_run=dry_run)
