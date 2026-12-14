"""Enterprise Prediction & Inference Engine — Sprint 6 Part 1, 6, 7.

Orchestrates real-time model loading, thread-safe caching, feature validation,
preprocessing, scikit-learn pipeline inference, postprocessing, batch CSV streaming,
prediction audit logging, and operational telemetry.

Architecture Dependency DAG:
    prediction_router -> inference_engine -> artifact_manager -> model_registry ...

Public API:
    load_model(model_id, algorithm, dataset_id)      -> ModelContainer
    predict(data, model_id, algorithm, ...)          -> Dict[str, Any]
    predict_batch(data, model_id, ..., batch_size)   -> Dict[str, Any]
    predict_proba(data, model_id, ...)               -> Dict[str, Any]
    validate_input(df, feature_columns)              -> ValidationResult
    preprocess_input(data, feature_columns)          -> pd.DataFrame
    postprocess_prediction(preds, probas, prob_type) -> List[Dict[str, Any]]
    clear_model_cache()                              -> None
    get_cached_models()                              -> List[Dict[str, Any]]
"""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence
import uuid

import joblib
import numpy as np
import pandas as pd

# Sprint 5A modules
from app.ml.artifact_manager import load_artifact
from app.ml.model_registry import (
    get_active_model,
    get_latest_model,
    get_model_by_id,
)

# Sprint 6 modules
from app.ml.inference_metrics import record_model_load, record_request
from app.ml.prediction_logger import log_prediction

logger = logging.getLogger("apex_ml.inference_engine")

# Directory for saving generated batch prediction CSVs
_PREDICTIONS_OUTPUT_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "uploads", "predictions")
)


# ---------------------------------------------------------------------------
# Custom Exception Classes
# ---------------------------------------------------------------------------

class ModelNotFoundError(Exception):
    """Raised when requested model ID or active model cannot be resolved."""
    pass


class InferenceValidationError(Exception):
    """Raised when input feature data fails schema, missing column, or type validation."""
    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.details = details or {}


# ---------------------------------------------------------------------------
# Container & Result Data Classes
# ---------------------------------------------------------------------------

class ModelContainer:
    """Thread-safe container holding an in-memory loaded model and its metadata."""

    def __init__(
        self,
        model_id: str,
        model_pipeline: Any,
        metadata: Dict[str, Any],
    ):
        self.model_id: str = model_id
        self.pipeline: Any = model_pipeline
        self.metadata: Dict[str, Any] = metadata
        self.algorithm: str = metadata.get("algorithm", "Unknown")
        self.model_version: str = metadata.get("model_version") or metadata.get("version", "v1.0.0")
        self.experiment_id: Optional[str] = metadata.get("experiment_id")
        self.problem_type: str = metadata.get("problem_type", "BinaryClassification")
        self.feature_columns: List[str] = metadata.get("feature_columns", [])
        self.target_column: str = metadata.get("target_column", "target")
        self.dataset_version: Optional[str] = metadata.get("dataset_version")
        self.classes_: Optional[np.ndarray] = getattr(model_pipeline, "classes_", None)
        raw_labels = metadata.get("class_labels")
        self.class_labels: Optional[List[str]] = [str(c) for c in raw_labels] if isinstance(raw_labels, list) and raw_labels else None
        self.loaded_at: str = datetime.now(timezone.utc).isoformat()

        # Introspect preprocessor column types & categories
        self.numeric_columns: List[str] = []
        self.categorical_columns: List[str] = []
        self.boolean_columns: List[str] = []
        self.categories_map: Dict[str, List[str]] = {}

        preprocessor = getattr(model_pipeline, "named_steps", {}).get("preprocessor")
        transformers_list = getattr(preprocessor, "transformers_", None) or getattr(preprocessor, "transformers", None)
        if transformers_list:
            for name, trans, cols in transformers_list:
                str_cols = [str(c) for c in cols] if isinstance(cols, (list, tuple, set)) else []
                if name in ("numeric", "num"):
                    self.numeric_columns.extend(str_cols)
                elif name == "boolean":
                    self.boolean_columns.extend(str_cols)
                elif name in ("categorical", "cat") or "cat" in str(name).lower():
                    self.categorical_columns.extend(str_cols)
                    encoder = None
                    if hasattr(trans, "named_steps"):
                        for step_obj in trans.named_steps.values():
                            if hasattr(step_obj, "categories_"):
                                encoder = step_obj
                                break
                    elif hasattr(trans, "categories_"):
                        encoder = trans

                    if encoder and hasattr(encoder, "categories_"):
                        for c, cats in zip(str_cols, encoder.categories_):
                            self.categories_map[c] = [str(x) for x in cats]


class ValidationResult:
    """Outcome of feature schema and data validation."""

    def __init__(
        self,
        is_valid: bool,
        cleaned_df: pd.DataFrame,
        errors: List[str],
        warnings: List[str],
        missing_columns: List[str],
        unexpected_columns: List[str],
    ):
        self.is_valid: bool = is_valid
        self.cleaned_df: pd.DataFrame = cleaned_df
        self.errors: List[str] = errors
        self.warnings: List[str] = warnings
        self.missing_columns: List[str] = missing_columns
        self.unexpected_columns: List[str] = unexpected_columns


# ---------------------------------------------------------------------------
# Global In-Memory Model Cache & Locks (bounded LRU)
# ---------------------------------------------------------------------------
_MAX_CACHED_MODELS = 16
_MODEL_CACHE: OrderedDict[str, ModelContainer] = OrderedDict()
_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Part 1: Model Loading & Caching
# ---------------------------------------------------------------------------

def load_model(
    model_id: Optional[str] = None,
    algorithm: Optional[str] = None,
    dataset_id: Optional[str] = None,
) -> ModelContainer:
    """Thread-safe, lazy-loading model retriever with in-memory caching.

    If model_id is not specified, automatically retrieves the active model
    (or latest model) matching algorithm/dataset_id filters.

    Args:
        model_id: Exact model_id from registry.
        algorithm: Optional algorithm name filter.
        dataset_id: Optional dataset_id filter.

    Returns:
        ModelContainer with loaded sklearn Pipeline and full metadata.

    Raises:
        ModelNotFoundError: If no matching model is found in registry or disk.
    """
    resolved_id = model_id

    # 1. Resolve model metadata from registry if model_id not supplied directly
    if not resolved_id:
        active_meta = get_active_model(algorithm=algorithm, dataset_id=dataset_id)
        if active_meta:
            resolved_id = active_meta["model_id"]
        else:
            latest_meta = get_latest_model(algorithm=algorithm, dataset_id=dataset_id)
            if latest_meta:
                resolved_id = latest_meta["model_id"]

    if not resolved_id:
        filters_str = f"algorithm='{algorithm}', dataset_id='{dataset_id}'" if (algorithm or dataset_id) else "any"
        raise ModelNotFoundError(f"No active or registered model found for {filters_str}.")

    # 2. Check in-memory cache (LRU touch)
    with _CACHE_LOCK:
        if resolved_id in _MODEL_CACHE:
            _MODEL_CACHE.move_to_end(resolved_id)
            return _MODEL_CACHE[resolved_id]

    # 3. Cache miss — load from disk via metadata and artifact manager
    meta = get_model_by_id(resolved_id)
    if not meta:
        raise ModelNotFoundError(f"Model metadata for '{resolved_id}' not found in registry.")

    model_path = meta.get("model_path")
    from app.ml.model_registry import resolve_model_binary_path
    resolved_path = resolve_model_binary_path(model_path, model_id=resolved_id, job_id=meta.get("job_id"))
    if resolved_path:
        model_path = resolved_path
    else:
        # Fallback to artifact manager
        model_path = load_artifact("model", model_id=resolved_id)
        if model_path:
            resolved_path = resolve_model_binary_path(model_path, model_id=resolved_id, job_id=meta.get("job_id"))
            if resolved_path:
                model_path = resolved_path

    if not model_path or not os.path.exists(model_path):
        raise ModelNotFoundError(
            f"Binary model file missing on disk for '{resolved_id}' (path: {model_path})."
        )

    try:
        pipeline = joblib.load(model_path)
    except Exception as exc:
        logger.error("Failed to load joblib binary for %s: %s", resolved_id, exc)
        raise ModelNotFoundError(f"Corrupted or unreadable model binary for '{resolved_id}': {exc}")

    # Robust fallback for feature_columns & target_column if missing in registry metadata
    if "feature_columns" not in meta or not meta["feature_columns"]:
        job_id = meta.get("job_id")
        if job_id:
            sidecar_path = os.path.join(os.path.dirname(model_path), f"{job_id}_metadata.json")
            if os.path.exists(sidecar_path):
                try:
                    with open(sidecar_path, "r", encoding="utf-8") as fh:
                        sidecar = json.load(fh)
                        meta["feature_columns"] = sidecar.get("feature_columns", [])
                        meta["target_column"] = sidecar.get("target_column", "target")
                except Exception:
                    pass

    if "feature_columns" not in meta or not meta["feature_columns"]:
        if hasattr(pipeline, "feature_names_in_"):
            meta["feature_columns"] = list(pipeline.feature_names_in_)

    container = ModelContainer(
        model_id=resolved_id,
        model_pipeline=pipeline,
        metadata=meta,
    )

    with _CACHE_LOCK:
        _MODEL_CACHE[resolved_id] = container
        _MODEL_CACHE.move_to_end(resolved_id)
        while len(_MODEL_CACHE) > _MAX_CACHED_MODELS:
            _MODEL_CACHE.popitem(last=False)

    record_model_load(resolved_id)
    logger.info("Successfully loaded and cached model %s (algo=%s)", resolved_id, container.algorithm)
    return container


def get_cached_models() -> List[Dict[str, Any]]:
    """Return summary of all currently cached in-memory models."""
    with _CACHE_LOCK:
        return [
            {
                "model_id": c.model_id,
                "algorithm": c.algorithm,
                "model_version": c.model_version,
                "problem_type": c.problem_type,
                "feature_count": len(c.feature_columns),
                "loaded_at": c.loaded_at,
            }
            for c in _MODEL_CACHE.values()
        ]


def clear_model_cache() -> None:
    """Clear all models from the in-memory cache."""
    with _CACHE_LOCK:
        _MODEL_CACHE.clear()
    logger.info("Cleared in-memory inference model cache.")


# ---------------------------------------------------------------------------
# Part 7: Input Preprocessing & Schema Validation
# ---------------------------------------------------------------------------

def preprocess_input(
    data: Any,
    feature_columns: List[str],
) -> pd.DataFrame:
    """Convert raw input data into a sanitized pandas DataFrame matching feature_columns ordering.

    Supports:
        - dict of single row
        - list of feature dicts
        - list of lists (matching feature_columns order)
        - pandas DataFrame

    Args:
        data: Raw input data.
        feature_columns: Expected list of feature column names.

    Returns:
        pd.DataFrame with columns strictly ordered by feature_columns.
    """
    if isinstance(data, pd.DataFrame):
        df = data.copy()
    elif isinstance(data, dict):
        df = pd.DataFrame([data])
    elif isinstance(data, list):
        if not data:
            df = pd.DataFrame(columns=feature_columns)
        elif isinstance(data[0], dict):
            df = pd.DataFrame(data)
        elif isinstance(data[0], (list, tuple)):
            df = pd.DataFrame(data, columns=feature_columns[: len(data[0])])
        else:
            # Single list of values
            df = pd.DataFrame([data], columns=feature_columns[: len(data)])
    else:
        df = pd.DataFrame(data)

    # Identify missing expected feature columns
    missing_cols = [c for c in feature_columns if c not in df.columns]

    # Initialize missing columns with NaN
    for col in missing_cols:
        df[col] = np.nan

    # Reorder columns strictly to match training expectations
    return pd.DataFrame(df[feature_columns])


def validate_input(
    df: pd.DataFrame,
    feature_columns: List[str],
    container: Optional[ModelContainer] = None,
) -> ValidationResult:
    """Validate DataFrame against feature columns and schema expectations.

    Smartly casts numeric columns to float64 (preventing scikit-learn SimpleImputer
    type casting crashes) while preserving categorical and boolean string representations.
    """
    errors: List[str] = []
    warnings: List[str] = []

    missing_cols = [c for c in feature_columns if c not in df.columns]
    if missing_cols:
        errors.append(f"Missing required feature columns: {missing_cols}")

    unexpected_cols = [c for c in df.columns if c not in feature_columns]
    if unexpected_cols:
        warnings.append(f"Input contains unexpected extra columns (ignored): {unexpected_cols[:5]}")

    cleaned_df = df.copy()

    # Determine numeric vs categorical columns from container introspection
    num_cols = set(container.numeric_columns) if container and container.numeric_columns else set()
    cat_cols = set(container.categorical_columns) if container and container.categorical_columns else set()
    bool_cols = set(container.boolean_columns) if container and container.boolean_columns else set()

    for col in feature_columns:
        if col not in cleaned_df.columns:
            continue

        s = cleaned_df[col]
        if col in bool_cols:
            # Boolean: convert truthy/falsy before numeric checks
            cleaned_df[col] = s.apply(
                lambda v: 0 if pd.isna(v) or v is None else (1 if str(v).strip().lower() in ("1", "1.0", "true", "yes", "y") else 0)
            )
            continue

        is_num = col in num_cols or (not cat_cols and pd.api.types.is_numeric_dtype(s))

        if is_num:
            # Coerce to float64 — required for scikit-learn SimpleImputer compatibility
            s_numeric = pd.Series(
                pd.to_numeric(s, errors="coerce"),
                index=cleaned_df.index,
                dtype="float64",
            )
            inf_mask = np.isinf(s_numeric)
            if inf_mask.any():
                warnings.append(f"Column '{col}' contains infinite values replaced with NaN.")
                s_numeric.loc[inf_mask] = np.nan
            cleaned_df[col] = s_numeric
        else:
            # Categorical or free-text: preserve missing as NaN so pipeline SimpleImputer handles it
            cleaned_df[col] = s.apply(lambda v: np.nan if pd.isna(v) or v is None else str(v).strip())

    is_valid = len(errors) == 0
    return ValidationResult(
        is_valid=is_valid,
        cleaned_df=cleaned_df,
        errors=errors,
        warnings=warnings,
        missing_columns=missing_cols,
        unexpected_columns=unexpected_cols,
    )


# ---------------------------------------------------------------------------
# Output Postprocessing
# ---------------------------------------------------------------------------

def postprocess_prediction(
    predictions: np.ndarray,
    probas: Optional[np.ndarray] = None,
    problem_type: str = "BinaryClassification",
    class_names: Optional[Sequence[Any]] = None,
    decode_label_indices: bool = False,
) -> List[Dict[str, Any]]:
    """Format raw scikit-learn model outputs into clean prediction dictionaries.

    Returns list of dicts with:
        - prediction (label or float)
        - confidence (float probability or None)
        - probabilities (dict of {class_name: prob} or None)
    """
    is_classification = "classification" in problem_type.lower()
    results: List[Dict[str, Any]] = []

    for i in range(len(predictions)):
        raw_pred = predictions[i]

        # Format label/value (decode LabelEncoder ints back to original class labels when stored)
        if is_classification:
            if decode_label_indices and class_names is not None and isinstance(raw_pred, (int, np.integer)):
                idx = int(raw_pred)
                pred_val = str(class_names[idx]) if 0 <= idx < len(class_names) else str(raw_pred)
            else:
                pred_val = str(raw_pred)
        else:
            try:
                pred_val = round(float(raw_pred), 6)
            except (ValueError, TypeError):
                pred_val = raw_pred

        confidence: Optional[float] = None
        prob_dict: Optional[Dict[str, float]] = None

        if is_classification and probas is not None and i < len(probas):
            row_p = probas[i]
            # Max probability = confidence
            confidence = round(float(np.max(row_p)), 6)

            # Build probability dictionary
            prob_dict = {}
            for cls_idx, p_val in enumerate(row_p):
                if class_names is not None and cls_idx < len(class_names):
                    c_name = str(class_names[cls_idx])
                else:
                    c_name = f"Class_{cls_idx}"
                prob_dict[c_name] = round(float(p_val), 6)

        results.append(
            {
                "prediction": pred_val,
                "confidence": confidence,
                "probabilities": prob_dict,
            }
        )

    return results


# ---------------------------------------------------------------------------
# Part 1 & 3: Single & Small Payload Prediction API
# ---------------------------------------------------------------------------

def predict(
    data: Any,
    model_id: Optional[str] = None,
    algorithm: Optional[str] = None,
    dataset_id: Optional[str] = None,
    return_probabilities: bool = True,
) -> Dict[str, Any]:
    """Execute end-to-end inference pipeline for a single sample or list of samples.

    Args:
        data: Feature dict, list of dicts, or DataFrame.
        model_id: Optional specific model ID.
        algorithm: Optional algorithm name filter if model_id is omitted.
        dataset_id: Optional dataset ID filter if model_id is omitted.
        return_probabilities: Whether to return class probability dictionary.

    Returns:
        Structured prediction response dictionary.

    Raises:
        ModelNotFoundError: If model cannot be loaded.
        InferenceValidationError: If feature inputs are invalid.
    """
    t0 = time.monotonic()
    pred_uuid = str(uuid.uuid4())

    try:
        # 1. Load model
        container = load_model(model_id=model_id, algorithm=algorithm, dataset_id=dataset_id)

        # 2. Preprocess input DataFrame
        df_raw = preprocess_input(data, container.feature_columns)

        # 3. Validate feature columns & types
        val_res = validate_input(df_raw, container.feature_columns, container=container)
        if not val_res.is_valid:
            raise InferenceValidationError(
                f"Feature validation failed: {'; '.join(val_res.errors)}",
                details={"missing_columns": val_res.missing_columns, "errors": val_res.errors},
            )

        X_input = val_res.cleaned_df

        # Align features strictly if pipeline or estimator expects specific feature names
        expected_feature_names = None
        if hasattr(container.pipeline, "feature_names_in_"):
            expected_feature_names = [str(c) for c in container.pipeline.feature_names_in_]
        elif hasattr(container.pipeline, "named_steps"):
            for s in container.pipeline.named_steps.values():
                if hasattr(s, "feature_names_in_"):
                    expected_feature_names = [str(c) for c in s.feature_names_in_]
                    break

        if expected_feature_names:
            for ef in expected_feature_names:
                if ef not in X_input.columns:
                    X_input[ef] = 0.0
            X_input = X_input[expected_feature_names]

        # 4. Model Prediction with resilient fallback
        try:
            preds = container.pipeline.predict(X_input)
        except (ValueError, TypeError) as pred_err:
            logger.info("DataFrame prediction failed (%s), attempting array fallback", pred_err)
            if hasattr(container.pipeline, "n_features_in_") and X_input.shape[1] != container.pipeline.n_features_in_:
                num_df = X_input.select_dtypes(include=[np.number])
                if num_df.shape[1] == container.pipeline.n_features_in_:
                    preds = container.pipeline.predict(num_df.values)
                else:
                    preds = container.pipeline.predict(X_input.iloc[:, :container.pipeline.n_features_in_].values)
            else:
                preds = container.pipeline.predict(X_input.values)

        # 5. Model Probabilities
        probas: Optional[np.ndarray] = None
        if (
            return_probabilities
            and "classification" in container.problem_type.lower()
            and hasattr(container.pipeline, "predict_proba")
        ):
            try:
                probas = container.pipeline.predict_proba(X_input)
            except Exception as exc:
                try:
                    probas = container.pipeline.predict_proba(X_input.values)
                except Exception:
                    logger.warning("predict_proba failed for %s: %s", container.model_id, exc)

        # 6. Postprocess
        resolved_class_names: Optional[Sequence[Any]] = (
            container.class_labels
            if container.class_labels is not None
            else (list(container.classes_) if container.classes_ is not None else None)
        )
        formatted_preds = postprocess_prediction(
            preds,
            probas=probas,
            problem_type=container.problem_type,
            class_names=resolved_class_names,
            decode_label_indices=container.class_labels is not None,
        )

        latency_ms = round((time.monotonic() - t0) * 1000.0, 3)

        # Record metrics & audit log
        record_request(
            latency_ms=latency_ms,
            success=True,
            model_id=container.model_id,
        )

        first_res = formatted_preds[0] if formatted_preds else {}
        log_prediction(
            {
                "prediction_id": pred_uuid,
                "model_id": container.model_id,
                "model_version": container.model_version,
                "experiment_id": container.experiment_id,
                "algorithm": container.algorithm,
                "latency_ms": latency_ms,
                "prediction": first_res.get("prediction"),
                "confidence": first_res.get("confidence"),
                "feature_count": len(container.feature_columns),
                "dataset_version": container.dataset_version,
                "status": "success",
                "sample_count": len(X_input),
            }
        )

        metadata = {
            "prediction_id": pred_uuid,
            "model_id": container.model_id,
            "model_version": container.model_version,
            "experiment_id": container.experiment_id,
            "algorithm": container.algorithm,
            "problem_type": container.problem_type,
            "latency_ms": latency_ms,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "feature_count": len(container.feature_columns),
        }

        if len(X_input) == 1:
            return {
                "prediction": first_res.get("prediction"),
                "confidence": first_res.get("confidence"),
                "probabilities": first_res.get("probabilities"),
                "metadata": metadata,
            }

        return {
            "total_samples": len(X_input),
            "successful_predictions": len(formatted_preds),
            "failed_predictions": 0,
            "predictions": formatted_preds,
            "latency_ms": latency_ms,
            "metadata": metadata,
        }

    except Exception as exc:
        latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
        record_request(
            latency_ms=latency_ms,
            success=False,
            model_id=model_id or "unknown",
            error=str(exc),
        )
        log_prediction(
            {
                "prediction_id": pred_uuid,
                "model_id": model_id or "unknown",
                "model_version": "unknown",
                "latency_ms": latency_ms,
                "status": "error",
                "error_message": str(exc),
            }
        )
        raise


def predict_proba(
    data: Any,
    model_id: Optional[str] = None,
    algorithm: Optional[str] = None,
    dataset_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Dedicated endpoint helper returning class probabilities."""
    res = predict(
        data=data,
        model_id=model_id,
        algorithm=algorithm,
        dataset_id=dataset_id,
        return_probabilities=True,
    )
    return res


# ---------------------------------------------------------------------------
# Part 6: Batch & CSV Inference Service
# ---------------------------------------------------------------------------

def predict_batch(
    data: Any,
    model_id: Optional[str] = None,
    algorithm: Optional[str] = None,
    dataset_id: Optional[str] = None,
    return_probabilities: bool = True,
    batch_size: int = 1000,
    save_csv: bool = False,
) -> Dict[str, Any]:
    """Batch inference service supporting large JSON arrays, DataFrames, and CSV file streams.

    Args:
        data: List of feature dicts, DataFrame, or CSV file path / bytes.
        model_id: Target model ID.
        algorithm: Optional algorithm name filter.
        dataset_id: Optional dataset ID filter.
        return_probabilities: Include probability distributions.
        batch_size: Chunk size for processing large datasets.
        save_csv: If True, exports predictions to a downloadable CSV file.

    Returns:
        BatchPredictionResponse dictionary.
    """
    t0 = time.monotonic()
    pred_uuid = str(uuid.uuid4())

    container = load_model(model_id=model_id, algorithm=algorithm, dataset_id=dataset_id)

    # Resolve data into a pandas DataFrame or iterable chunk reader
    if isinstance(data, str) and os.path.exists(data):
        df_input = pd.read_csv(data)
    elif isinstance(data, bytes):
        df_input = pd.read_csv(io.BytesIO(data))
    else:
        df_input = preprocess_input(data, container.feature_columns)

    total_samples = len(df_input)
    if total_samples == 0:
        return {
            "total_samples": 0,
            "successful_predictions": 0,
            "failed_predictions": 0,
            "predictions": [],
            "latency_ms": 0.0,
            "metadata": {
                "prediction_id": pred_uuid,
                "model_id": container.model_id,
                "model_version": container.model_version,
                "experiment_id": container.experiment_id,
                "algorithm": container.algorithm,
                "problem_type": container.problem_type,
                "latency_ms": 0.0,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "feature_count": len(container.feature_columns),
            },
            "csv_download_url": None,
        }

    preview_predictions: List[Dict[str, Any]] = []
    from collections import Counter
    class_distribution_counter = Counter()
    total_confidence_sum = 0.0
    confidence_count = 0

    # Optional CSV Export Setup
    csv_url: Optional[str] = None
    csv_path: Optional[str] = None
    if save_csv:
        os.makedirs(_PREDICTIONS_OUTPUT_DIR, exist_ok=True)
        csv_filename = f"prediction_{pred_uuid[:8]}.csv"
        csv_path = os.path.join(_PREDICTIONS_OUTPUT_DIR, csv_filename)
        csv_url = f"/api/v1/predict/download/{csv_filename}"

    # Use optimal chunk size (e.g. 10,000) for high-speed vectorized throughput
    chunk_size = max(1000, min(25000, batch_size))

    resolved_class_names: Optional[Sequence[Any]] = (
        container.class_labels
        if container.class_labels is not None
        else (list(container.classes_) if container.classes_ is not None else None)
    )

    # Process in chunks of chunk_size
    for start_idx in range(0, total_samples, chunk_size):
        end_idx = min(start_idx + chunk_size, total_samples)
        chunk_df = df_input.iloc[start_idx:end_idx].copy()
        chunk_aligned = preprocess_input(chunk_df, container.feature_columns)

        val_res = validate_input(chunk_aligned, container.feature_columns, container=container)
        if not val_res.is_valid:
            raise InferenceValidationError(
                f"Batch feature validation failed: {'; '.join(val_res.errors)}",
                details={"missing_columns": val_res.missing_columns, "errors": val_res.errors},
            )
        X_chunk = val_res.cleaned_df

        chunk_preds = container.pipeline.predict(X_chunk)
        chunk_probas: Optional[np.ndarray] = None
        if (
            return_probabilities
            and "classification" in container.problem_type.lower()
            and hasattr(container.pipeline, "predict_proba")
        ):
            try:
                chunk_probas = container.pipeline.predict_proba(X_chunk)
            except Exception:
                chunk_probas = None

        chunk_formatted = postprocess_prediction(
            chunk_preds,
            probas=chunk_probas,
            problem_type=container.problem_type,
            class_names=resolved_class_names,
            decode_label_indices=container.class_labels is not None,
        )

        # Retain top 100 rows only for API response preview (prevents 1M-dict heap exhaustion)
        if len(preview_predictions) < 100:
            preview_predictions.extend(chunk_formatted[: 100 - len(preview_predictions)])

        # Update summary statistics incrementally
        chunk_predictions = [item["prediction"] for item in chunk_formatted]
        class_distribution_counter.update(str(p) for p in chunk_predictions)
        for item in chunk_formatted:
            conf = item.get("confidence")
            if conf is not None:
                total_confidence_sum += float(conf)
                confidence_count += 1

        # Stream write directly to CSV (neutralize formula-injection prefixes on string cells)
        if save_csv and csv_path:
            chunk_df["prediction"] = chunk_predictions
            chunk_confidences = [item.get("confidence") for item in chunk_formatted]
            if any(c is not None for c in chunk_confidences):
                chunk_df["confidence"] = pd.Series(
                    [c if c is not None else np.nan for c in chunk_confidences],
                    index=chunk_df.index,
                    dtype=float,
                )
            for export_col in chunk_df.columns:
                if chunk_df[export_col].dtype == object:
                    chunk_df[export_col] = chunk_df[export_col].apply(
                        lambda v: (
                            f"'{v}"
                            if isinstance(v, str) and len(v) > 0 and v[0] in ("=", "+", "-", "@", "\t", "\r")
                            else v
                        )
                    )
            chunk_df.to_csv(
                csv_path,
                mode="a" if start_idx > 0 else "w",
                header=(start_idx == 0),
                index=False,
            )

    latency_ms = round((time.monotonic() - t0) * 1000.0, 3)

    record_request(
        latency_ms=latency_ms,
        success=True,
        model_id=container.model_id,
    )

    log_prediction(
        {
            "prediction_id": pred_uuid,
            "model_id": container.model_id,
            "model_version": container.model_version,
            "experiment_id": container.experiment_id,
            "algorithm": container.algorithm,
            "latency_ms": latency_ms,
            "prediction": "batch",
            "feature_count": len(container.feature_columns),
            "status": "success",
            "is_batch": True,
            "sample_count": total_samples,
        }
    )

    metadata = {
        "prediction_id": pred_uuid,
        "model_id": container.model_id,
        "model_version": container.model_version,
        "experiment_id": container.experiment_id,
        "algorithm": container.algorithm,
        "problem_type": container.problem_type,
        "latency_ms": latency_ms,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "feature_count": len(container.feature_columns),
    }

    avg_conf = (
        round(total_confidence_sum / confidence_count, 4)
        if confidence_count > 0
        else None
    )

    return {
        "total_samples": total_samples,
        "successful_predictions": total_samples,
        "failed_predictions": 0,
        "predictions": preview_predictions,
        "class_distribution": dict(class_distribution_counter) if class_distribution_counter else None,
        "avg_confidence": avg_conf,
        "latency_ms": latency_ms,
        "metadata": metadata,
        "csv_download_url": csv_url,
    }
