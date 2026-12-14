"""Phase 2 Runtime Stability & ML Correctness Regression Tests.

Verifies key Phase 2 fixes across FastAPI routing, V6B monitoring, shared
identifier detection, CSV/data-quality validators, ML training/inference guards,
atomic I/O helpers, and exam deadline enforcement without requiring live DB/Redis.
"""

from __future__ import annotations

import json
import os
import threading
import types
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException
from sklearn.compose import ColumnTransformer
from sklearn.dummy import DummyClassifier
from sklearn.pipeline import Pipeline
from starlette.testclient import TestClient

from app.core.atomic_io import atomic_write_json
from app.core.column_utils import is_identifier_column_name
from app.dependencies import get_current_active_user, get_current_user
from app.ingestion.csv_validator import validate_csv_file
from app.ingestion.data_quality_validator import _check_duplicates
from app.main import app
from app.ml import engine as ml_engine
from app.ml import inference_engine
from app.ml.dataset_loader import DatasetContext, DatasetValidationError
from app.ml.monitoring import alert_engine, monitoring_registry, performance_monitor, report_generator
from app.models.user import UserRole
from app.routers import experiments as experiments_router
from app.routers import predictions as predictions_router
from app.routers.classrooms import _check_exam_deadline


def _make_user(role: UserRole = UserRole.admin) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        role=role,
        email="phase2-tester@example.com",
        full_name="Phase 2 Tester",
        is_active=True,
        is_suspended=False,
    )


def test_models_leaderboard_route_not_shadowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """/api/v1/models/leaderboard must match experiments.router, not /models/{model_id}."""
    dummy_user = _make_user()
    monkeypatch.setattr(
        experiments_router,
        "generate_leaderboard",
        lambda **kwargs: {
            "metric": kwargs.get("metric", "accuracy"),
            "leaderboard": [],
            "total_models": 0,
        },
    )
    app.dependency_overrides[get_current_active_user] = lambda: dummy_user
    app.dependency_overrides[get_current_user] = lambda: dummy_user
    try:
        client = TestClient(app)
        resp = client.get("/api/v1/models/leaderboard")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert "leaderboard" in body
    assert body["leaderboard"] == []


def test_predict_batch_accepts_json_and_multipart_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /api/v1/predict/batch must dispatch cleanly for both JSON and CSV uploads."""
    dummy_user = _make_user()
    calls: list[dict] = []

    def _fake_predict_batch(**kwargs):
        calls.append(kwargs)
        return {
            "model_id": kwargs.get("model_id") or "mdl-test",
            "total_rows": 1,
            "predictions": [{"prediction": 1}],
        }

    monkeypatch.setattr(predictions_router, "predict_batch", _fake_predict_batch)
    app.dependency_overrides[get_current_active_user] = lambda: dummy_user
    app.dependency_overrides[get_current_user] = lambda: dummy_user
    try:
        client = TestClient(app)
        json_resp = client.post(
            "/api/v1/predict/batch",
            json={"model_id": "mdl-json", "data": [{"x": 1.0}]},
        )
        csv_resp = client.post(
            "/api/v1/predict/batch",
            data={"model_id": "mdl-csv", "return_probabilities": "false"},
            files={"file": ("inputs.csv", b"x\n1.0\n", "text/csv")},
        )
    finally:
        app.dependency_overrides.clear()

    assert json_resp.status_code == 200
    assert csv_resp.status_code == 200
    assert len(calls) == 2
    assert calls[0]["model_id"] == "mdl-json"
    assert calls[0]["save_csv"] is False
    assert isinstance(calls[0]["data"], list)
    assert calls[1]["model_id"] == "mdl-csv"
    assert calls[1]["save_csv"] is True
    assert calls[1]["return_probabilities"] is False
    assert isinstance(calls[1]["data"], (bytes, bytearray))


def test_monitoring_alert_perf_and_summary_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alert section lookup, performance check baseline keys, and system summary formatting."""
    # 1. Nested check section lookup in evaluate_rule
    rule = {
        "rule_id": "rule-dist",
        "name": "Distribution Shift",
        "check": "distribution_drift",
        "metric": "shift_score",
        "operator": ">",
        "threshold": 0.25,
        "severity": "WARNING",
    }
    report = {"distribution_drift": {"shift_score": 0.42}}
    triggered = alert_engine.evaluate_rule(rule, report)
    assert triggered is not None
    assert triggered["rule_id"] == "rule-dist"
    assert triggered["actual_value"] == 0.42

    # 2. run_performance_check reading baseline metadata + submitting actuals in tmp_path
    actuals_root = tmp_path / "actuals"
    actuals_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        monitoring_registry,
        "_actuals_dir",
        lambda mid: str(actuals_root / mid),
    )

    records = [
        {"prediction_id": f"p-{i}", "prediction": "yes" if i % 2 == 0 else "no"}
        for i in range(6)
    ]
    actuals = [
        {"log_id_ref": f"p-{i}", "actual": "no"}  # degraded vs baseline
        for i in range(6)
    ]
    os.makedirs(actuals_root / "mon-1", exist_ok=True)
    performance_monitor.submit_actuals("mon-1", actuals)

    perf_report = performance_monitor.run_performance_check(
        monitoring_id="mon-1",
        model_id="mdl-1",
        prediction_records=records,
        performance_baseline={
            "task_type": "classification",
            "training_metrics": {"accuracy": 0.95},
        },
        config={"min_actuals": 5, "metrics": ["accuracy"]},
    )
    assert perf_report.get("insufficient_data") is not True
    assert perf_report["task_type"] == "classification"
    assert perf_report["primary_metric_name"] == "accuracy"
    assert perf_report["degradation_detected"] is True
    assert perf_report["performance_degraded"] is True

    # 3. generate_system_summary handles p95_ms and error_rate cleanly
    summary = report_generator.generate_system_summary(
        {"latency": {"p95_ms": 42.5}, "throughput_rpm": 12.0, "error_rate": 0.05}
    )
    assert "42.5ms" in summary
    assert "12.0 rpm" in summary
    assert "5.0%" in summary


def test_is_identifier_column_name_boundaries() -> None:
    """Shared identifier column matcher must avoid substring false positives."""
    for positive in ("id", "user_id", "customerId", "record_uuid", "order_pk"):
        assert is_identifier_column_name(positive) is True, positive
    for negative in ("valid", "paid", "width", "video", "provide"):
        assert is_identifier_column_name(negative) is False, negative


def test_csv_validator_rejects_blank_headers(tmp_path: Path) -> None:
    """validate_csv_file must reject CSVs containing blank header column names."""
    bad_csv = tmp_path / "blank_header.csv"
    bad_csv.write_text("col_a,,col_c\n1,2,3\n", encoding="utf-8")
    bad_res = validate_csv_file(str(bad_csv), max_size_bytes=1024 * 1024)
    assert bad_res.is_valid is False

    good_csv = tmp_path / "valid.csv"
    good_csv.write_text("col_a,col_b,col_c\n1,2,3\n", encoding="utf-8")
    good_res = validate_csv_file(str(good_csv), max_size_bytes=1024 * 1024)
    assert good_res.is_valid is True


def test_data_quality_check_duplicates_handles_ragged_rows() -> None:
    """_check_duplicates must handle csv.DictReader ragged rows with None keys/lists."""
    issues: list[Any] = []
    rows: list[dict[Any, Any]] = [
        {"a": "1", None: ["extra1", "extra2"]},
        {"a": "1", None: ["extra1", "extra2"]},
        {"a": None, "b": "2"},
    ]
    dup_count = _check_duplicates(rows, row_count=3, issues=issues)
    assert dup_count == 1
    assert len(issues) == 1


def test_regression_rejects_non_numeric_target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """execute_ml_training_pipeline_sync must raise DatasetValidationError on non-numeric regression targets."""
    df = pd.DataFrame(
        {
            "x": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            "label": ["cat", "dog", "bird", "cat", "dog", "bird"],
        }
    )
    csv_path = tmp_path / "text_target.csv"
    df.to_csv(csv_path, index=False)

    ctx = DatasetContext(
        dataset_id="ds-nonnum",
        file_path=str(csv_path),
        dataframe=df,
        target_column="label",
        feature_columns=["x"],
        numeric_columns=["x"],
        categorical_columns=[],
        boolean_columns=[],
        datetime_columns=[],
        missing_per_column={},
        row_count=len(df),
        column_count=2,
    )

    monkeypatch.setattr(ml_engine, "start_experiment", lambda **kwargs: "exp-test")
    monkeypatch.setattr(ml_engine, "update_job_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(ml_engine, "load_dataset_context", lambda **kwargs: ctx)
    monkeypatch.setattr(ml_engine, "build_dataset_version", lambda *args, **kwargs: "v1")

    with pytest.raises(DatasetValidationError, match="numeric target column"):
        ml_engine.execute_ml_training_pipeline_sync(
            "job-nonnum-reg",
            {
                "dataset_id": "ds-nonnum",
                "target_column": "label",
                "feature_columns": ["x"],
                "algorithm": "linear_regression",
                "recommended_task": "regression",
            },
        )


def test_inference_validation_label_decoding_and_lru_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify boolean/categorical validation, LabelEncoder class decoding, and bounded LRU cache."""
    # 1. validate_input preserves booleans as 0/1 and missing categoricals as NaN
    preprocessor = ColumnTransformer(
        transformers=[
            ("numeric", "passthrough", ["age"]),
            ("boolean", "passthrough", ["is_active"]),
            ("categorical", "passthrough", ["city"]),
        ]
    )
    pipeline = Pipeline([("preprocessor", preprocessor), ("model", DummyClassifier())])
    container = inference_engine.ModelContainer(
        model_id="mdl-val",
        model_pipeline=pipeline,
        metadata={
            "feature_columns": ["age", "is_active", "city"],
            "class_labels": ["No", "Yes"],
        },
    )

    raw_df = pd.DataFrame(
        [
            {"age": 30, "is_active": "true", "city": "NYC"},
            {"age": 25, "is_active": "no", "city": None},
        ]
    )
    val_res = inference_engine.validate_input(
        raw_df, ["age", "is_active", "city"], container=container
    )
    assert val_res.is_valid is True
    assert list(val_res.cleaned_df["is_active"]) == [1, 0]
    assert val_res.cleaned_df["city"].iloc[0] == "NYC"
    assert pd.isna(val_res.cleaned_df["city"].iloc[1])

    # 2. postprocess_prediction decodes LabelEncoder integer indices using class_labels
    decoded = inference_engine.postprocess_prediction(
        predictions=np.array([np.int64(1), np.int64(0)]),
        probas=np.array([[0.2, 0.8], [0.9, 0.1]]),
        problem_type="BinaryClassification",
        class_names=container.class_labels,
        decode_label_indices=True,
    )
    assert decoded[0]["prediction"] == "Yes"
    assert decoded[1]["prediction"] == "No"
    assert decoded[0]["probabilities"] == {"No": 0.2, "Yes": 0.8}

    # 3. _MODEL_CACHE evicts LRU entries cleanly past _MAX_CACHED_MODELS
    dummy_bin = tmp_path / "dummy.joblib"
    dummy_bin.write_bytes(b"placeholder")
    monkeypatch.setattr(inference_engine, "_MODEL_CACHE", OrderedDict())
    monkeypatch.setattr(inference_engine, "record_model_load", lambda *args, **kwargs: None)
    monkeypatch.setattr(inference_engine.joblib, "load", lambda *args, **kwargs: pipeline)
    monkeypatch.setattr(
        "app.ml.model_registry.resolve_model_binary_path",
        lambda *args, **kwargs: str(dummy_bin),
    )
    monkeypatch.setattr(
        inference_engine,
        "get_model_by_id",
        lambda mid: {
            "model_id": mid,
            "model_path": str(dummy_bin),
            "feature_columns": ["age", "is_active", "city"],
        },
    )

    max_cap = inference_engine._MAX_CACHED_MODELS
    for idx in range(max_cap + 3):
        inference_engine.load_model(model_id=f"mdl-{idx:02d}")

    cached_ids = list(inference_engine._MODEL_CACHE.keys())
    assert len(cached_ids) == max_cap
    assert "mdl-00" not in cached_ids
    assert f"mdl-{max_cap + 2:02d}" in cached_ids


def test_exam_deadline_strict_utc_enforcement() -> None:
    """Past close_time must reject even when session_data is IN_PROGRESS."""
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()

    with pytest.raises(HTTPException) as exc_info:
        _check_exam_deadline({"close_time": past}, session_data={"status": "IN_PROGRESS"})
    assert exc_info.value.status_code == 403

    _check_exam_deadline({"close_time": future}, session_data={"status": "IN_PROGRESS"})


def test_atomic_write_json_leaves_no_temp_files(tmp_path: Path) -> None:
    """atomic_write_json persists valid JSON and leaves no leftover .tmp files."""
    target = tmp_path / "nested" / "state.json"
    lock = threading.RLock()
    atomic_write_json(target, {"status": "ok", "count": 42}, lock=lock)

    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "ok", "count": 42}
    leftover = [p.name for p in target.parent.iterdir() if p.name != "state.json"]
    assert leftover == []
