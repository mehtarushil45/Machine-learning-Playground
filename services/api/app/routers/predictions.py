"""Prediction & Inference REST API Router — Sprint 6 Part 3.

Provides REST endpoints for:
  - Single & row-wise model inference: POST /api/v1/predict
  - Batch JSON and CSV file inference: POST /api/v1/predict/batch
  - Inference-ready model discovery: GET /api/v1/predict/models
  - Model inference metadata schema: GET /api/v1/predict/models/{id}
  - Inference engine telemetry & health: GET /api/v1/predict/health
  - Prediction CSV download: GET /api/v1/predict/download/{filename}
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError

from app.ml.inference_engine import (
    InferenceValidationError,
    ModelNotFoundError,
    get_cached_models,
    predict,
    predict_batch,
    _PREDICTIONS_OUTPUT_DIR,
)
from app.ml.inference_metrics import get_metrics_summary
from app.ml.model_registry import get_model_by_id, list_models
from app.ml.prediction_logger import get_recent_logs
from app.schemas.prediction import (
    BatchPredictionRequest,
    PredictionRequest,
)

from app.dependencies import get_current_user

router = APIRouter(
    prefix="/predict",
    tags=["Prediction & Inference"],
    dependencies=[Depends(get_current_user)],  # ← all inference endpoints require auth
)


# ---------------------------------------------------------------------------
# 1. Single / Row-wise Inference Endpoint
# ---------------------------------------------------------------------------

@router.post(
    "",
    summary="Execute real-time model inference",
    response_model=None,
)
async def predict_endpoint(request: PredictionRequest) -> Any:
    """Run real-time inference on a feature dictionary or list of feature dicts."""
    try:
        res = predict(
            data=request.data,
            model_id=request.model_id,
            algorithm=request.algorithm,
            dataset_id=request.dataset_id,
            return_probabilities=request.return_probabilities,
        )
        return res

    except ModelNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except InferenceValidationError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error_type": "ValidationError",
                "message": str(exc),
                "details": exc.details,
            },
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Inference execution failed: {str(exc)}",
        )


# ---------------------------------------------------------------------------
# 2. Batch & CSV File Inference Endpoint
# ---------------------------------------------------------------------------

@router.post(
    "/batch",
    summary="Execute batch inference (JSON array or CSV file upload)",
    response_model=None,
)
async def predict_batch_endpoint(raw_request: Request) -> Any:
    """Execute high-throughput batch predictions via JSON payload or uploaded CSV file."""
    try:
        content_type = (raw_request.headers.get("content-type") or "").lower()

        # Case A: JSON Request Payload
        if "application/json" in content_type or not content_type:
            try:
                payload_raw = await raw_request.json()
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid JSON request body: {exc}",
                ) from exc
            try:
                req_obj = BatchPredictionRequest.model_validate(payload_raw)
            except ValidationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=exc.errors(),
                ) from exc
            return predict_batch(
                data=req_obj.data,
                model_id=req_obj.model_id,
                algorithm=req_obj.algorithm,
                dataset_id=req_obj.dataset_id,
                return_probabilities=req_obj.return_probabilities,
                batch_size=req_obj.batch_size or 1000,
                save_csv=False,
            )

        # Case B: Multipart CSV File Upload
        if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
            form = await raw_request.form()
            uploaded = form.get("file")
            model_id = str(form["model_id"]) if form.get("model_id") is not None else None
            algorithm = str(form["algorithm"]) if form.get("algorithm") is not None else None
            dataset_id = str(form["dataset_id"]) if form.get("dataset_id") is not None else None
            raw_bs = form.get("batch_size")
            try:
                batch_size = int(str(raw_bs)) if raw_bs is not None else 1000
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="batch_size must be an integer.",
                ) from exc
            raw_rp = form.get("return_probabilities")
            return_probabilities = (
                True
                if raw_rp is None
                else str(raw_rp).strip().lower() not in {"false", "0", "no"}
            )
            if uploaded is not None and not isinstance(uploaded, str) and hasattr(uploaded, "read"):
                filename = getattr(uploaded, "filename", None) or ""
                if not filename.lower().endswith(".csv"):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Batch upload must be a valid .csv file.",
                    )
                content = await uploaded.read()
                return predict_batch(
                    data=content,
                    model_id=model_id,
                    algorithm=algorithm,
                    dataset_id=dataset_id,
                    return_probabilities=return_probabilities,
                    batch_size=batch_size,
                    save_csv=True,
                )

        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide either a JSON body or multipart CSV file.",
        )

    except HTTPException:
        raise
    except ModelNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except InferenceValidationError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error_type": "ValidationError",
                "message": str(exc),
                "details": exc.details,
            },
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Batch inference failed: {str(exc)}",
        )


# ---------------------------------------------------------------------------
# 3. Model Discovery Endpoints
# ---------------------------------------------------------------------------

@router.get(
    "/models",
    summary="List active models available for prediction",
)
async def list_inference_models(
    algorithm: Optional[str] = Query(None),
    dataset_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    """List registered ACTIVE models ready for inference."""
    active_models = list_models(
        status="ACTIVE",
        algorithm=algorithm,
        dataset_id=dataset_id,
    )
    return {
        "total_active_models": len(active_models),
        "models": active_models,
    }


@router.get(
    "/models/{model_id}",
    summary="Get inference schema & metadata for a model",
)
async def get_inference_model_schema(model_id: str) -> Dict[str, Any]:
    """Retrieve expected input feature schema, target column, and problem type for model_id."""
    meta = get_model_by_id(model_id)
    if not meta:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Model '{model_id}' not found in registry.",
        )
    return {
        "model_id": meta.get("model_id"),
        "algorithm": meta.get("algorithm"),
        "model_version": meta.get("model_version") or meta.get("version"),
        "problem_type": meta.get("problem_type"),
        "dataset_id": meta.get("dataset_id"),
        "target_column": meta.get("target_column"),
        "feature_columns": meta.get("feature_columns", []),
        "status": meta.get("status"),
        "metrics": meta.get("metrics"),
    }


# ---------------------------------------------------------------------------
# 4. Engine Health & Operational Metrics
# ---------------------------------------------------------------------------

@router.get(
    "/health",
    summary="Inference engine health & telemetry statistics",
)
async def inference_engine_health() -> Dict[str, Any]:
    """Return operational metrics, rolling latencies, error breakdown, and cached models status."""
    cached = get_cached_models()
    metrics = get_metrics_summary(cached_model_count=len(cached))
    recent_logs = get_recent_logs(limit=10)

    return {
        "status": "HEALTHY",
        "cached_models": cached,
        "telemetry": metrics,
        "recent_audit_logs": recent_logs,
    }


# ---------------------------------------------------------------------------
# 5. Batch CSV File Download Endpoint
# ---------------------------------------------------------------------------

@router.get(
    "/download/{filename}",
    summary="Download batch prediction CSV file",
)
async def download_prediction_csv(filename: str):
    """Download a generated batch prediction CSV file."""
    clean_name = os.path.basename(filename)
    csv_path = os.path.join(_PREDICTIONS_OUTPUT_DIR, clean_name)

    if not os.path.exists(csv_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Prediction CSV file '{clean_name}' not found or expired.",
        )

    return FileResponse(
        path=csv_path,
        media_type="text/csv",
        filename=clean_name,
    )
