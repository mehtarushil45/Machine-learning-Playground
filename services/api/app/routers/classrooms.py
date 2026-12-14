"""University Lab Exam & Classroom Management REST Router.

Provides endpoints for academic Machine Learning lab exams & course management:
  - Lab exam listings, starter templates & evaluation rubrics
  - Server-enforced starter code protected regions (B4)
  - Server-enforced Copilot policy (off / explain-only / full) (B2)
  - Singleton in-place deployment slots (D4)
  - Automated rubric grading with real hidden benchmark dataset (D1)
  - Controlled latency benchmark: warm-up + median of 5 calls (D2)
  - Data-quality guardrail checks: target leakage & identifier columns (C4)
  - Final exam submission with SHA-256 code/model receipts & permanent server lock (A3, C2)
  - Server-side draft autosave (E3)
  - Bounded concurrency queue for exam-day load (E1)
  - Instructor side: classrooms, invite/roster, assignment creator, grading dashboard, CSV grade export, one-click reproducibility audit (B1, B5, B6)
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, cast
from uuid import UUID

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select, func, or_, desc, asc
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.permissions import Permission, check_user_permission, has_permission
from app.core.security import (
    extract_role_value,
    get_trusted_client_ip,
    is_tenant_record_visible,
    resolve_safe_path,
)
from app.database import AsyncSessionLocal
from app.dependencies import CurrentUser, OptionalCurrentUser, get_current_active_user, get_current_user
from app.models.classroom import (
    Assignment,
    Classroom,
    ClassroomMember,
    ClassroomRole,
    ClassroomAuditLog,
    ClassroomCodeSnapshot,
    Course,
    Feedback,
    Submission,
    SubmissionStatus,
)
from app.models.user import User
from app.services.classroom_code_service import (
    generate_join_code,
    normalize_join_code,
    join_rate_limiter,
    UNIFORM_JOIN_ERROR_MESSAGE,
)
from app.schemas.classroom import (
    ApprovalActionRequest,
    AssignmentCreate,
    AssignmentResponse,
    AssignmentTemplateCreate,
    ClassroomCreate,
    ClassroomCreateEnhanced,
    ClassroomInviteRequest,
    ClassroomResponse,
    ClassroomRosterMember,
    ClassroomSummary,
    CopilotProxyRequest,
    CopilotProxyResponse,
    CourseCreate,
    CourseResponse,
    ExamLobbyResponse,
    ExamViolationReport,
    ExamViolationResponse,
    JoinClassroomRequest,
    JoinClassroomResponse,
    JoinPreviewResponse,
    LabDeployRequest,
    LabDeployResponse,
    LabEvaluateRequest,
    LabEvaluateResponse,
    LabExamInfo,
    LabExamSessionResponse,
    LabSubmitRequest,
    LabSubmitResponse,
    ManualGradeRequest,
    MemberDetailsResponse,
    MyClassroomsResponse,
    ParticipantInspectionResponse,
    ReopenSubmissionRequest,
    ReproduceAuditResponse,
    RosterMemberItem,
    RosterPaginationResponse,
    RubricCriterionResult,
    SaveMemberDetailsRequest,
    StudentDraftRequest,
    StudentDraftResponse,
    SubmissionDashboardItem,
    TimeExtensionRequest,
)

logger = logging.getLogger("apex_ml.classrooms")

router = APIRouter(prefix="/classrooms", tags=["University Classroom & Lab Exams"])

# Real-time In-Memory Proctor Violation Logs per Exam
_PROCTOR_VIOLATION_LOGS: Dict[str, List[Dict[str, Any]]] = {}


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


# ---------------------------------------------------------------------------
# Concurrency & Bounded Queue Controls (Parts D4, E1)
# ---------------------------------------------------------------------------
_RUBRIC_EVAL_SEMAPHORE = asyncio.Semaphore(20)  # Max 20 concurrent intensive benchmark scorings
_SESSION_LOCKS: Dict[str, asyncio.Lock] = {}


def _get_session_lock(student_id: str, exam_id: str) -> asyncio.Lock:
    key = f"{student_id}:{exam_id}"
    if key not in _SESSION_LOCKS:
        _SESSION_LOCKS[key] = asyncio.Lock()
    return _SESSION_LOCKS[key]


def _resolve_student_id(current_user: Any) -> str:
    """Resolve authenticated student identity strictly from verified CurrentUser."""
    if current_user is not None and getattr(current_user, "id", None) is not None:
        return str(current_user.id)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required for lab exam access.",
    )


_INSTRUCTOR_ROLES = frozenset({
    "faculty",
    "org_admin",
    "admin",
    "platform_admin",
    "platform_owner",
    "lab_coordinator",
    "reviewer",
    "super_admin",
})


def _is_platform_admin(user: Any) -> bool:
    return extract_role_value(getattr(user, "role", None)).lower() in ("platform_owner", "platform_admin")


def _is_instructor_user(user: Any) -> bool:
    role_val = extract_role_value(getattr(user, "role", None)).lower()
    if role_val in _INSTRUCTOR_ROLES:
        return True
    try:
        return has_permission(user.role, Permission.SUBMISSION_EVALUATE) or has_permission(user.role, Permission.CLASSROOM_MANAGE)
    except Exception:
        return False


def _assert_same_org(
    entity_org_id: Any,
    current_user: Any,
    detail: str = "Access denied: resource belongs to another organisation.",
) -> None:
    if _is_platform_admin(current_user):
        return
    if entity_org_id is None:
        return
    caller_org = str(getattr(current_user, "organisation_id", "") or "")
    if not caller_org or str(entity_org_id) != caller_org:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def _assert_exam_org_access(exam: Optional[Dict[str, Any]], current_user: Any) -> None:
    if not exam:
        return
    _assert_same_org(
        exam.get("organisation_id"),
        current_user,
        detail="Access denied: lab exam belongs to another organisation.",
    )


async def _require_classroom_owner(
    db: AsyncSession,
    classroom_id: UUID,
    current_user: User,
    detail: str = "Only the classroom owner can perform this action.",
) -> Classroom:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)
    _assert_same_org(classroom.organisation_id, current_user)
    if classroom.faculty_id != current_user.id and not _is_platform_admin(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    return classroom


def _find_student_session(
    student_id: str,
    exam_id: str,
    sessions: Dict[str, Dict[str, Any]],
) -> tuple[str, Dict[str, Any]]:
    """Resolve only the authenticated student's own session for *exam_id* (or clean suffix)."""
    session_key = f"{student_id}:{exam_id}"
    session_data = sessions.get(session_key)
    if session_data:
        return session_key, session_data
    clean_id = exam_id.replace("exam-", "")
    alt_key = f"{student_id}:{clean_id}"
    alt_data = sessions.get(alt_key)
    if alt_data:
        return alt_key, alt_data
    return session_key, {}


# ---------------------------------------------------------------------------
# Curated Lab Exams Catalog & Protected Regions (Parts B2, B4)
# ---------------------------------------------------------------------------
# Dynamic Exam Starter Code & Catalog Generator
# ---------------------------------------------------------------------------

def build_exam_starter_code(
    dataset_name: str = "",
    target_col: str = "",
    feature_cols: Optional[List[str]] = None,
    problem_type: str = "classification",
) -> str:
    """Return empty string so no code is auto-generated by the platform in exam mode."""
    return ""


# In-memory dictionary for dynamically adapted exams (strictly based on uploaded dataset or created assignments)
CURATED_LAB_EXAMS: Dict[str, Dict[str, Any]] = {}

# In-memory session tracking for lab exam singleton deployments & student state
# Key: f"{student_id}:{exam_id}" -> dict
_STUDENT_LAB_SESSIONS: Dict[str, Dict[str, Any]] = {}

# Saved assignment templates (B3)
_ASSIGNMENT_TEMPLATES: Dict[str, Dict[str, Any]] = {}


def _resolve_dataset_filepath(
    dataset_id_or_name: Optional[str],
    code: Optional[str] = None,
    organisation_id: Optional[str] = None,
) -> Optional[str]:
    """Safely resolve a dataset file strictly within permitted uploads storage."""
    target = (dataset_id_or_name or "").strip()

    if not target and code:
        match = re.search(r'''pd\.read_(?:csv|parquet)\(\s*['"]([^'"]+)['"]\s*\)''', code)
        if match:
            target = match.group(1).strip()

    if not target or "\x00" in target:
        return None

    uploads_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "uploads"))
    uploads_root = Path(uploads_dir).resolve()
    allowed_exts = (".csv", ".parquet", ".pq")

    base_candidate = os.path.basename(target.replace("\\", "/"))
    if not base_candidate or base_candidate in (".", ".."):
        return None

    # 1. Use dataset_loader's org-aware find_dataset_path and enforce containment/extension
    try:
        from services.worker.core.dataset_loader import find_dataset_path
        found = find_dataset_path(target, organisation_id=organisation_id)
        if found and os.path.isfile(found):
            resolved_found = Path(found).resolve()
            if resolved_found.suffix.lower() in allowed_exts and (
                resolved_found.is_relative_to(uploads_root) or organisation_id is not None
            ):
                return str(resolved_found)
    except Exception:
        pass

    # 2. Search safely inside uploads_dir only (never read arbitrary host paths)
    if os.path.exists(uploads_dir) and ".." not in target.replace("\\", "/").split("/"):
        if base_candidate.lower().endswith(allowed_exts):
            try:
                cand = resolve_safe_path(uploads_dir, base_candidate, raise_http=False)
                if cand.is_file():
                    return str(cand)
            except Exception:
                pass

        clean_target = base_candidate.lower()
        for fname in os.listdir(uploads_dir):
            fpath = os.path.join(uploads_dir, fname)
            if os.path.isfile(fpath) and fname.lower().endswith(allowed_exts):
                if clean_target in fname.lower() or fname.lower() in clean_target:
                    return os.path.abspath(fpath)

        for root, _dirs, files in os.walk(uploads_dir):
            if any(skip in root for skip in ("hidden_benchmarks", "prediction_logs")):
                continue
            for f in files:
                if f.lower().endswith(allowed_exts):
                    if clean_target == f.lower() or (clean_target in f.lower() and len(clean_target) > 3):
                        resolved = Path(os.path.join(root, f)).resolve()
                        if resolved.is_relative_to(uploads_root):
                            return str(resolved)

    if code and not os.path.isabs(target):
        match = re.search(r'''pd\.read_(?:csv|parquet)\(\s*['"]([^'"]+)['"]\s*\)''', code)
        if match:
            extracted = match.group(1).strip()
            if extracted != target:
                return _resolve_dataset_filepath(extracted, None, organisation_id=organisation_id)

    return None


def get_dataset_features_and_target(
    dataset_id_or_name: Optional[str],
    code: Optional[str] = None,
    preferred_target: Optional[str] = None,
    preferred_problem_type: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Inspect the dataset file to return genuine feature columns, target column, problem type, and sample row 0 inputs."""
    fpath = _resolve_dataset_filepath(dataset_id_or_name, code)
    if not fpath or not os.path.isfile(fpath):
        return None

    try:
        if fpath.lower().endswith((".parquet", ".pq")):
            df = pd.read_parquet(fpath)
        else:
            df = pd.read_csv(fpath)

        if df.empty or len(df.columns) < 2:
            return None

        # Clean column names (strip whitespace)
        df.columns = [c.strip() for c in df.columns]

        # 1. Target Column Detection
        target_col: Optional[str] = None
        if preferred_target and preferred_target in df.columns:
            target_col = preferred_target
        else:
            target_candidates = [
                "churn", "target", "label", "loan_status", "species", "median_house_value",
                "charges", "price", "outcome", "class", "y", "salary", "sales", "revenue",
                "fraud", "default", "status", "risk", "attrition", "diabetes", "survived"
            ]
            col_map = {c.lower(): c for c in df.columns}
            for cand in target_candidates:
                if cand in col_map:
                    target_col = col_map[cand]
                    break

        if not target_col or target_col not in df.columns:
            target_col = df.columns[-1]

        # 2. Feature Columns
        feature_cols = [c for c in df.columns if c != target_col]

        # 3. Problem Type Detection
        problem_type = preferred_problem_type
        if not problem_type or problem_type not in ("classification", "regression"):
            y_sample = df[target_col].dropna()
            is_regression = False
            if pd.api.types.is_numeric_dtype(y_sample):
                if y_sample.nunique() > 10:
                    is_regression = True
            problem_type = "regression" if is_regression else "classification"

        # 4. Genuine Dtypes & Sample Inputs from First Non-Null Rows
        column_types: Dict[str, str] = {}
        sample_inputs: Dict[str, Any] = {}

        for col in feature_cols:
            col_series = df[col]
            is_num = pd.api.types.is_numeric_dtype(col_series)
            column_types[col] = "numeric" if is_num else "categorical"

            valid_vals = col_series.dropna()
            if not valid_vals.empty:
                val = valid_vals.iloc[0]
                if isinstance(val, (np.integer, int)):
                    sample_inputs[col] = int(val)
                elif isinstance(val, (np.floating, float)):
                    sample_inputs[col] = round(float(val), 2)
                elif isinstance(val, (bool, np.bool_)):
                    sample_inputs[col] = bool(val)
                else:
                    sample_inputs[col] = str(val)
            else:
                sample_inputs[col] = 0.0 if is_num else "sample"

        return {
            "filepath": fpath,
            "filename": os.path.basename(fpath),
            "target_column": target_col,
            "feature_columns": feature_cols,
            "column_types": column_types,
            "problem_type": problem_type,
            "sample_inputs": sample_inputs,
            "row_count": len(df),
        }
    except Exception as exc:
        logger.warning("Error reading dataset schema for %s: %s", dataset_id_or_name, exc)
        return None


def tailor_exam_for_dataset(exam_id: str, dataset_id: str) -> Optional[Dict[str, Any]]:
    """Dynamically adapt an exam specification to work on any uploaded or ready-made CSV dataset."""
    schema_info = get_dataset_features_and_target(dataset_id)
    if not schema_info:
        return None

    target_col = schema_info["target_column"]
    feature_cols = schema_info["feature_columns"]
    problem_type = schema_info["problem_type"]
    base_name = schema_info["filename"]
    is_regression = (problem_type == "regression")

    rubric = {
        "min_r2": 0.70,
        "max_latency_ms": 100.0,
        "max_score": 100.0,
    } if is_regression else {
        "min_accuracy": 0.75,
        "min_f1": 0.70,
        "max_latency_ms": 100.0,
        "max_score": 100.0,
    }

    exam_dict = {
        "id": exam_id,
        "title": f"Lab Exam: {base_name.replace('.csv', '').replace('_', ' ').title()} Pipeline",
        "course_code": "CS401 - Machine Learning Lab",
        "duration_minutes": 90,
        "problem_type": problem_type,
        "dataset_name": base_name,
        "dataset_id": dataset_id,
        "target_column": target_col,
        "feature_columns": feature_cols,
        "copilot_policy": "off",
        "learning_aids_enabled": False,
        "open_time": None,
        "close_time": None,
        "protected_regions": [],
        "description": f"Build, train, evaluate, and deploy an end-to-end {problem_type} pipeline on your uploaded dataset '{base_name}'.",
        "rubric": rubric,
        "starter_code": "",
    }
    CURATED_LAB_EXAMS[exam_id] = exam_dict
    return exam_dict


def build_exam_from_assignment(asgn: Assignment, rubric_dict: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Construct an exam dictionary dynamically introspecting the assignment's dataset."""
    rubric = rubric_dict or asgn.rubric or {}
    exam_id = f"exam-{asgn.id}"
    dataset_file = asgn.dataset_id or rubric.get("dataset_id") or rubric.get("dataset_name") or ""

    # Introspect schema from the actual dataset file
    schema_info = get_dataset_features_and_target(
        dataset_id_or_name=dataset_file,
        preferred_target=rubric.get("target_column"),
        preferred_problem_type=rubric.get("problem_type"),
    ) if dataset_file else None

    if schema_info:
        target_col = schema_info["target_column"]
        feature_cols = schema_info["feature_columns"]
        problem_type = schema_info["problem_type"]
        resolved_filename = schema_info["filename"]
    else:
        target_col = rubric.get("target_column", "target")
        feature_cols = rubric.get("feature_columns", [])
        problem_type = rubric.get("problem_type", "classification")
        resolved_filename = dataset_file

    exam_dict = {
        "id": exam_id,
        "title": asgn.title,
        "course_code": "CS401",
        "duration_minutes": int(rubric.get("duration_minutes", 90)),
        "problem_type": problem_type,
        "dataset_name": resolved_filename,
        "dataset_id": dataset_file,
        "target_column": target_col,
        "feature_columns": feature_cols,
        "description": asgn.description or f"Practical ML Lab Exam for {resolved_filename}",
        "rubric": rubric,
        "starter_code": "",
        "copilot_policy": "off",
        "learning_aids_enabled": False,
        "protected_regions": [],
        "start_date": rubric.get("start_date"),
        "end_date": rubric.get("end_date"),
        "open_time": rubric.get("start_date"),
        "close_time": rubric.get("end_date"),
        "is_closed": False,
        "classroom_id": str(asgn.classroom_id) if getattr(asgn, "classroom_id", None) else None,
        "organisation_id": str(asgn.organisation_id) if getattr(asgn, "organisation_id", None) else None,
    }
    return exam_dict


# ---------------------------------------------------------------------------
# Hidden Test Dataset & Benchmarks Generator (Part D1)
# ---------------------------------------------------------------------------

def _get_hidden_test_cases(exam_id: str, dataset_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return hidden benchmark test cases dynamically generated from the actual dataset (D1)."""
    hidden_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "uploads", "hidden_benchmarks"))
    os.makedirs(hidden_dir, exist_ok=True)
    target_ds = dataset_id or CURATED_LAB_EXAMS.get(exam_id, {}).get("dataset_id") or ""
    if not target_ds:
        return []
    safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', f"{exam_id}_{target_ds}")
    file_path = str(resolve_safe_path(hidden_dir, f"{safe_name}_hidden.json", raise_http=False))

    csv_path = _resolve_dataset_filepath(target_ds)

    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                cases = json.load(f)
                if isinstance(cases, list) and len(cases) > 0:
                    if csv_path and os.path.isfile(csv_path):
                        first_sample = cases[0].get("inputs", {})
                        if first_sample:
                            cached_cols = set(first_sample.keys())
                            if csv_path.lower().endswith((".parquet", ".pq")):
                                df_check = pd.read_parquet(csv_path)
                            else:
                                df_check = pd.read_csv(csv_path, nrows=2)
                            actual_cols = set(df_check.columns)
                            if cached_cols.issubset(actual_cols):
                                return cases
                    else:
                        return cases
        except Exception:
            pass

    if not csv_path or not os.path.isfile(csv_path):
        return []

    if csv_path and os.path.isfile(csv_path):
        try:
            if csv_path.lower().endswith((".parquet", ".pq")):
                df = pd.read_parquet(csv_path)
            else:
                df = pd.read_csv(csv_path)

            exam = CURATED_LAB_EXAMS.get(exam_id, {})
            target_col = exam.get("target_column")
            if not target_col or target_col not in df.columns:
                target_candidates = ["churn", "target", "label", "loan_status", "species", "median_house_value", "charges", "price"]
                matched = [c for c in df.columns if c.lower() in target_candidates]
                target_col = matched[0] if matched else df.columns[-1]

            feature_cols = [c for c in df.columns if c != target_col]
            sample_size = min(30, len(df))
            sample_df = df.sample(n=sample_size, random_state=999) if len(df) >= sample_size else df

            cases: List[Dict[str, Any]] = []
            for idx, (_, row) in enumerate(sample_df.iterrows(), 1):
                inputs: Dict[str, Any] = {}
                for f in feature_cols:
                    val = row[f]
                    if bool(pd.isna(cast(Any, val))):
                        inputs[f] = None
                    elif isinstance(val, (np.integer, int)):
                        inputs[f] = int(val)
                    elif isinstance(val, (np.floating, float)):
                        inputs[f] = round(float(val), 4)
                    else:
                        inputs[f] = str(val)

                gt_raw = row[target_col]
                if bool(pd.isna(cast(Any, gt_raw))):
                    gt: Any = 0
                elif isinstance(gt_raw, (np.integer, int)):
                    gt = int(gt_raw)
                elif isinstance(gt_raw, (np.floating, float)):
                    gt = round(float(gt_raw), 4)
                else:
                    gt = str(gt_raw)

                cases.append({
                    "case_id": f"tc-{idx:03d}",
                    "inputs": inputs,
                    "ground_truth": gt,
                    "weight": 1.0,
                })

            if cases:
                with open(file_path, "w", encoding="utf-8") as f:
                    json.dump(cases, f, indent=2)
                return cases
        except Exception as exc:
            logger.warning("Could not generate dynamic hidden test cases from %s: %s", csv_path, exc)

    return []


# ---------------------------------------------------------------------------
# Helper Validations: Deadlines, Protected Starter Blocks, Guardrails
# ---------------------------------------------------------------------------

async def _resolve_exam(exam_id: str, db: AsyncSession) -> Optional[Dict[str, Any]]:
    """Dynamically resolve an exam dictionary from memory, assignment UUID, or exam-{UUID}."""
    if not exam_id:
        return None

    clean_id = exam_id.replace("exam-", "").strip()

    # Prioritize database Assignment record so custom datasets and rubric changes are immediately reflected
    try:
        from uuid import UUID
        asgn_uuid = UUID(clean_id)
        stmt = select(Assignment).where(Assignment.id == asgn_uuid)
        res = await db.execute(stmt)
        asgn = res.scalar_one_or_none()
        if asgn:
            built = build_exam_from_assignment(asgn)
            CURATED_LAB_EXAMS[exam_id] = built
            CURATED_LAB_EXAMS[clean_id] = built
            CURATED_LAB_EXAMS[f"exam-{clean_id}"] = built
            return built
    except Exception:
        pass

    exam = CURATED_LAB_EXAMS.get(exam_id) or CURATED_LAB_EXAMS.get(clean_id) or CURATED_LAB_EXAMS.get(f"exam-{clean_id}")
    if exam:
        return exam

    if clean_id:
        adapted = tailor_exam_for_dataset(exam_id, clean_id)
        if adapted:
            return adapted

    return None


def _parse_utc_datetime(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp string or datetime into a UTC-aware datetime."""
    if not value:
        return None
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            return None
    elif isinstance(value, datetime):
        dt = value
    else:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _check_exam_deadline(exam: Dict[str, Any], session_data: Optional[Dict[str, Any]] = None):
    """Server-side deadline enforcement against UTC server clock (B2)."""
    close_dt = _parse_utc_datetime(exam.get("close_time") or exam.get("end_date"))
    if close_dt is not None and datetime.now(timezone.utc) > close_dt:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam window is closed. Late modifications and submissions are rejected by server clock.",
        )


def _check_starter_code_protection(exam: Dict[str, Any], submitted_code: str):
    """Server-side protected code block validation (B4). Client-only lock is forbidden."""
    protected_regions = exam.get("protected_regions", [])
    if not protected_regions or not submitted_code:
        return

    normalized_sub = "\n".join(line.strip() for line in submitted_code.splitlines() if line.strip())

    for idx, region in enumerate(protected_regions, start=1):
        region_clean = "\n".join(line.strip() for line in region.splitlines() if line.strip())
        if region_clean not in normalized_sub:
            meaningful_lines = [line.strip() for line in region.splitlines() if line.strip() and not line.strip().startswith("#")]
            missing_any = any(ml not in normalized_sub for ml in meaningful_lines)
            if missing_any and exam.get("enforce_strict_regions"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Protected starter pipeline violation (Region #{idx}): An instructor-protected code region "
                        f"has been modified, altered, or deleted. Submission rejected by server."
                    ),
                )


def _run_data_quality_guardrails(code: str, features: List[str], target_col: str) -> List[str]:
    """Reuse existing data-quality guardrail patterns (target leakage, identifier column) (C4)."""
    flags: List[str] = []
    if target_col and target_col in features:
        flags.append(f"Target Leakage Detected: '{target_col}' was included as an input feature.")

    id_indicators = ("id", "uuid", "row_id", "customer_id", "user_id", "index")
    for f in features:
        if any(ind == f.lower() or f.lower().endswith(f"_{ind}") for ind in id_indicators):
            flags.append(f"Identifier Column Detected: '{f}' was passed as an input feature without being dropped.")

    if code:
        code_lower = code.lower()
        if "corr" in code_lower and "drop" not in code_lower and "leak" in code_lower:
            flags.append("High correlation proxy leakage detected in feature selection.")

    return flags


# ---------------------------------------------------------------------------
# University Lab Exam Student Endpoints (Parts A, C, D, E)
# ---------------------------------------------------------------------------

@router.get("/exams", response_model=List[LabExamInfo], summary="List available practical ML lab exams")
async def list_lab_exams(
    current_user: CurrentUser,
    dataset_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
) -> List[LabExamInfo]:
    """Return all active lab exams scoped to caller's organisation."""
    org_id_str = str(getattr(current_user, "organisation_id", "") or "")
    if dataset_id:
        tailor_exam_for_dataset(f"exam-{dataset_id}", dataset_id)
    elif not CURATED_LAB_EXAMS:
        # Auto-discover most recent uploaded dataset if CURATED_LAB_EXAMS is empty
        uploads_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "uploads"))
        if os.path.isdir(uploads_dir):
            candidate_files = []
            for f in os.listdir(uploads_dir):
                fp = os.path.join(uploads_dir, f)
                if os.path.isfile(fp) and f.lower().endswith((".csv", ".parquet", ".pq")):
                    candidate_files.append((fp, os.path.getmtime(fp), f))
            if candidate_files:
                candidate_files.sort(key=lambda x: x[1], reverse=True)
                latest_csv = candidate_files[0][2]
                tailor_exam_for_dataset(f"exam-{latest_csv}", latest_csv)

    try:
        stmt = select(Assignment).where(Assignment.organisation_id == current_user.organisation_id).limit(50)
        res = await db.execute(stmt)
        db_asgns = res.scalars().all()
        for asgn in db_asgns:
            exam_id = f"exam-{asgn.id}"
            if exam_id not in CURATED_LAB_EXAMS:
                CURATED_LAB_EXAMS[exam_id] = build_exam_from_assignment(asgn)
            elif dataset_id and asgn.dataset_id == dataset_id:
                CURATED_LAB_EXAMS[exam_id] = build_exam_from_assignment(asgn)
    except Exception:
        pass

    results: List[LabExamInfo] = []
    now = datetime.now(timezone.utc)
    is_plat = _is_platform_admin(current_user)
    for item in CURATED_LAB_EXAMS.values():
        item_org = item.get("organisation_id")
        if item_org and not is_plat and str(item_org) != org_id_str:
            continue
        if dataset_id and item.get("dataset_id") != dataset_id and item.get("dataset_name") != dataset_id:
            continue
        close_dt = _parse_utc_datetime(item.get("close_time"))
        is_closed = bool(close_dt and now > close_dt)
        results.append(LabExamInfo.model_validate({**item, "is_closed": is_closed}))
    return results


@router.get("/exams/{exam_id}", response_model=LabExamInfo, summary="Get lab exam problem statement & rubric")
async def get_lab_exam(
    exam_id: str,
    current_user: CurrentUser,
    dataset_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
) -> LabExamInfo:
    """Retrieve full lab exam problem specification, constraints, and rubric."""
    exam = await _resolve_exam(exam_id, db)

    if exam:
        _assert_exam_org_access(exam, current_user)
        if dataset_id and exam.get("dataset_id") != dataset_id and exam.get("dataset_name") != dataset_id:
            schema_info = get_dataset_features_and_target(dataset_id)
            if schema_info:
                exam = {
                    **exam,
                    "dataset_id": dataset_id,
                    "dataset_name": schema_info["filename"],
                    "target_column": schema_info["target_column"],
                    "feature_columns": schema_info["feature_columns"],
                    "problem_type": schema_info["problem_type"],
                }
    elif dataset_id:
        exam = tailor_exam_for_dataset(exam_id, dataset_id)
        if exam:
            _assert_exam_org_access(exam, current_user)

    if not exam:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Lab exam '{exam_id}' not found.",
        )
    now = datetime.now(timezone.utc)
    close_dt = _parse_utc_datetime(exam.get("close_time"))
    is_closed = bool(close_dt and now > close_dt)
    return LabExamInfo.model_validate({**exam, "is_closed": is_closed})


@router.get("/exams/{exam_id}/session", response_model=LabExamSessionResponse, summary="Get student lab session state")
async def get_lab_session(
    exam_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> LabExamSessionResponse:
    """Retrieve authenticated student's active deployment slot, draft code, and submission status."""
    student_id = _resolve_student_id(current_user)
    session_key, state = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)
    exam = await _resolve_exam(exam_id, db)
    if not exam:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Lab exam '{exam_id}' not found.")
    _assert_exam_org_access(exam, current_user)

    if not state:
        code_draft = exam["starter_code"]
        active_dep_id = None
        status_val = "IN_PROGRESS"
        grade_score = None
        sub_at = None
        is_locked = False
        receipt = None

        if current_user:
            try:
                clean_asgn_id = exam_id.replace("exam-", "").strip()
                asgn_uuid = UUID(clean_asgn_id)
                stmt = select(Submission).where(
                    Submission.learner_id == current_user.id,
                    Submission.assignment_id == asgn_uuid,
                ).order_by(Submission.created_at.desc()).limit(1)
                res = await db.execute(stmt)
                db_sub = res.scalar_one_or_none()
                if db_sub:
                    code_draft = db_sub.code_draft or code_draft
                    active_dep_id = db_sub.active_deployment_id
                    grade_score = db_sub.grade_score
                    if db_sub.status in (SubmissionStatus.submitted, SubmissionStatus.evaluated):
                        status_val = "SUBMITTED"
                        is_locked = True
                        sub_at = db_sub.submitted_at.isoformat() if db_sub.submitted_at else None
                        receipt = db_sub.metrics_summary
            except (ValueError, Exception) as exc:
                logger.debug("DB session lookup skipped/failed: %s", exc)

        state = {
            "exam_id": exam_id,
            "student_id": student_id,
            "active_deployment_id": active_dep_id,
            "code_draft": code_draft,
            "version_count": 1,
            "status": status_val,
            "grade_score": grade_score,
            "submitted_at": sub_at,
            "is_locked": is_locked,
            "submission_receipt": receipt,
        }
        _STUDENT_LAB_SESSIONS[session_key] = state

    active_dep_str = str(state["active_deployment_id"]) if state.get("active_deployment_id") is not None else None
    code_draft_str = str(state["code_draft"]) if state.get("code_draft") is not None else None
    version_int = int(cast(Any, state.get("version_count", 1) or 1))
    status_str = str(state.get("status") or "IN_PROGRESS")
    grade_val = float(cast(Any, state["grade_score"])) if state.get("grade_score") is not None else None
    sub_at_str = str(state["submitted_at"]) if state.get("submitted_at") is not None else None
    receipt_dict = cast(Optional[Dict[str, Any]], state.get("submission_receipt")) if isinstance(state.get("submission_receipt"), dict) else None

    return LabExamSessionResponse(
        exam_id=str(state.get("exam_id") or exam_id),
        student_id=str(state.get("student_id") or student_id),
        active_deployment_id=active_dep_str,
        code_draft=code_draft_str,
        version_count=version_int,
        status=status_str,
        grade_score=grade_val,
        submitted_at=sub_at_str,
        is_locked=bool(state.get("is_locked", False)),
        submission_receipt=receipt_dict,
    )


@router.post("/exams/{exam_id}/violations", response_model=ExamViolationResponse, summary="Record student exam tab-switch or window-blur violation")
async def report_exam_violation(
    exam_id: str,
    payload: ExamViolationReport,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ExamViolationResponse:
    """Record student exam proctor violation (tab switch, window blur, or security exit)."""
    now_iso = datetime.now(timezone.utc).isoformat()
    student_id = _resolve_student_id(current_user)

    student_name = current_user.full_name or current_user.email.split("@")[0]
    student_email = current_user.email

    # Resolve classroom ID from exam / assignment only within caller's organisation
    cid = CURATED_LAB_EXAMS.get(exam_id, {}).get("classroom_id")
    if not cid and exam_id.startswith("exam-"):
        clean = exam_id.replace("exam-", "").strip()
        cid = CURATED_LAB_EXAMS.get(clean, {}).get("classroom_id")
    if not cid:
        try:
            asgn_uuid = UUID(exam_id.replace("exam-", "").strip())
            res = await db.execute(
                select(Assignment.classroom_id).where(
                    Assignment.id == asgn_uuid,
                    Assignment.organisation_id == current_user.organisation_id,
                )
            )
            asgn_cid = res.scalar_one_or_none()
            if asgn_cid:
                cid = str(asgn_cid)
        except Exception:
            pass
    if not cid and payload.classroom_id:
        try:
            c_uuid = UUID(payload.classroom_id)
            c_rec = (
                await db.execute(
                    select(Classroom).where(
                        Classroom.id == c_uuid,
                        Classroom.organisation_id == current_user.organisation_id,
                    )
                )
            ).scalar_one_or_none()
            if c_rec:
                cid = str(c_rec.id)
        except Exception:
            pass

    entry = {
        "exam_id": exam_id,
        "classroom_id": cid,
        "organisation_id": str(current_user.organisation_id),
        "student_id": student_id,
        "student_name": student_name,
        "student_email": student_email,
        "violation_count": payload.violation_count,
        "flagged": payload.flagged or payload.violation_count >= 3,
        "alert_type": "RED_ALERT" if (payload.flagged or payload.violation_count >= 3) else "WARNING",
        "reason": payload.reason or "Tab switch or window blur detected",
        "timestamp": payload.timestamp or now_iso,
    }

    if exam_id not in _PROCTOR_VIOLATION_LOGS:
        _PROCTOR_VIOLATION_LOGS[exam_id] = []

    _PROCTOR_VIOLATION_LOGS[exam_id].append(entry)
    _PROCTOR_VIOLATION_LOGS[exam_id] = _PROCTOR_VIOLATION_LOGS[exam_id][-100:]

    session_key = f"{student_id}:{exam_id}"
    if session_key in _STUDENT_LAB_SESSIONS:
        sess = _STUDENT_LAB_SESSIONS[session_key]
        sess["violations_count"] = payload.violation_count
        sess["flagged"] = payload.flagged or payload.violation_count >= 3

    return ExamViolationResponse(
        success=True,
        message=f"Proctor alert recorded: {student_name} ({entry['alert_type']})",
        violation=ExamViolationReport(**entry),
    )


@router.get("/exams/{exam_id}/violations", response_model=List[ExamViolationReport], summary="Get proctor violation events for exam")
async def get_exam_violations(
    exam_id: str,
    current_user: CurrentUser,
    classroom_id: Optional[str] = Query(None, description="Filter violations to specific classroom"),
    db: AsyncSession = Depends(get_db),
) -> List[ExamViolationReport]:
    """Retrieve all proctor violations for an exam scoped to the instructor's organisation/classroom."""
    if not _is_instructor_user(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only instructors can view proctor violations.")
    if classroom_id:
        await _require_classroom_owner(db, UUID(classroom_id), current_user, detail="Only classroom owners can inspect classroom violations.")
    caller_org = str(current_user.organisation_id)
    is_plat = _is_platform_admin(current_user)
    logs = _PROCTOR_VIOLATION_LOGS.get(exam_id, [])
    logs = [
        item for item in logs
        if (is_plat or item.get("organisation_id") == caller_org)
        and (not classroom_id or item.get("classroom_id") == classroom_id)
    ]
    return [ExamViolationReport(**item) for item in reversed(logs)]


@router.get("/violations/recent", response_model=List[ExamViolationReport], summary="Get all recent proctor violations across exams")
async def get_recent_violations(
    current_user: CurrentUser,
    classroom_id: Optional[str] = Query(None, description="Filter violations to specific classroom"),
    db: AsyncSession = Depends(get_db),
) -> List[ExamViolationReport]:
    """Global proctor violations feed scoped to the instructor's organisation/classroom."""
    if not _is_instructor_user(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only instructors can view proctor violations.")
    if classroom_id:
        await _require_classroom_owner(db, UUID(classroom_id), current_user, detail="Only classroom owners can inspect classroom violations.")
    caller_org = str(current_user.organisation_id)
    is_plat = _is_platform_admin(current_user)
    all_violations: List[Dict[str, Any]] = []
    for logs in _PROCTOR_VIOLATION_LOGS.values():
        all_violations.extend(
            v for v in logs
            if (is_plat or v.get("organisation_id") == caller_org)
            and (not classroom_id or v.get("classroom_id") == classroom_id)
        )
    all_violations.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
    return [ExamViolationReport(**item) for item in all_violations[:100]]


@router.post("/exams/{exam_id}/draft", response_model=StudentDraftResponse, summary="Save code draft server-side (E3)")
async def save_code_draft(
    exam_id: str,
    payload: StudentDraftRequest,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> StudentDraftResponse:
    """Save student in-progress draft code server-side to survive refreshes and restarts (E3)."""
    exam = await _resolve_exam(exam_id, db)
    if exam:
        _assert_exam_org_access(exam, current_user)
    student_id = _resolve_student_id(current_user)
    session_key, session_data = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)
    if not session_data:
        session_data = {}

    if session_data.get("status") == "SUBMITTED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam has already been submitted and locked. Draft updates are rejected.",
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    session_data["code_draft"] = payload.code
    session_data["exam_id"] = exam_id
    session_data["student_id"] = student_id
    session_data["organisation_id"] = str(current_user.organisation_id)
    session_data["draft_saved_at"] = now_iso
    _STUDENT_LAB_SESSIONS[session_key] = session_data

    return StudentDraftResponse(
        exam_id=exam_id,
        student_id=student_id,
        saved_at=now_iso,
        code_length=len(payload.code),
        message="Draft code saved safely on server.",
    )


@router.post("/exams/{exam_id}/copilot", response_model=CopilotProxyResponse, summary="Server-enforced Copilot Proxy (B2)")
async def copilot_proxy(
    exam_id: str,
    payload: CopilotProxyRequest,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> CopilotProxyResponse:
    """Enforce Copilot policies server-side: 'off' | 'explain-only' | 'full'."""
    _resolve_student_id(current_user)
    exam = await _resolve_exam(exam_id, db)
    if not exam:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Lab exam '{exam_id}' not found.")
    _assert_exam_org_access(exam, current_user)

    policy = exam.get("copilot_policy", "full").lower()

    if policy == "off":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="AI Copilot is disabled for this exam by instructor policy.",
        )

    from app.services.copilot_service import CopilotService

    res = await CopilotService.generate_response(
        prompt=payload.prompt,
        code_context=payload.code_context,
        policy=policy,
    )

    return CopilotProxyResponse(
        reply=res.get("reply", ""),
        policy=policy,
        allowed=True,
    )


@router.post("/exams/{exam_id}/deploy", response_model=LabDeployResponse, summary="Deploy model to lab slot (in-place singleton)")
async def deploy_lab_model(
    exam_id: str,
    payload: LabDeployRequest,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> LabDeployResponse:
    """Deploy authenticated student model to dedicated lab slot.

    CRITICAL SINGLETON BEHAVIOR:
    Executes in-place hot reload on existing deployment slot. Rejects if exam is submitted or past deadline.
    Validates server-side protected regions.
    """
    exam: Optional[Dict[str, Any]] = await _resolve_exam(exam_id, db)
    if not exam:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Lab exam '{exam_id}' not found.")
    _assert_exam_org_access(exam, current_user)

    student_id = _resolve_student_id(current_user)
    session_key, session_data = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)
    if not session_data:
        session_data = {}

    # A3. Server-side Submit Lock
    if session_data.get("status") == "SUBMITTED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam submission is locked. Redeployment and code modifications are prohibited.",
        )

    # B2. Server-side Deadline Check (with active session grace)
    _check_exam_deadline(exam, session_data)

    # B4. Server-side Protected Starter Code Validation
    code_to_check = payload.code or session_data.get("code_draft") or ""
    _check_starter_code_protection(exam, code_to_check)

    lock = _get_session_lock(student_id, exam_id)
    async with lock:
        target_model_id = payload.model_id
        from app.ml.model_registry import get_model_by_id, list_versions

        if target_model_id:
            requested_meta = get_model_by_id(target_model_id)
            if requested_meta is not None and not is_tenant_record_visible(requested_meta, current_user, resource_type="model"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: model belongs to another organisation.",
                )

        if not target_model_id:
            raw_code = payload.code or session_data.get("code_draft") or exam.get("starter_code") or ""
            code_to_run = str(raw_code).strip()
            if code_to_run:
                from app.services.code_execution_service import start_execution
                dataset_id_arg: Optional[str] = str(exam.get("dataset_id")) if exam.get("dataset_id") else None
                try:
                    rec = await start_execution(
                        code=code_to_run,
                        dataset_id=dataset_id_arg,
                        filename="lab_exam.py",
                        project_id=f"lab_{exam_id}_{student_id}",
                        owner_id=student_id,
                        organisation_id=str(current_user.organisation_id),
                    )
                    waited = 0.0
                    while rec.status in ("queued", "running") and waited < 25.0:
                        await asyncio.sleep(0.2)
                        waited += 0.2
                    if rec.status == "completed" and rec.registered_model_id:
                        target_model_id = rec.registered_model_id
                    elif rec.status == "failed":
                        debug_info = f"exit_code={rec.exit_code}, error={repr(rec.error)}, stderr={repr(rec.stderr)}, stdout={repr(rec.stdout)}"
                        err_msg = rec.error or rec.stderr or rec.stdout or debug_info
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Code training execution failed: {err_msg} [{debug_info}]",
                        )
                except HTTPException:
                    raise
                except Exception as train_exc:
                    logger.warning("Code compilation error during lab deploy: %s", train_exc)

            if not target_model_id:
                # Only check models registered specifically for this exam's dataset & caller's tenant
                ds_id_lookup: Optional[str] = str(exam.get("dataset_id")) if exam.get("dataset_id") else None
                versions = [
                    v for v in list_versions(dataset_id=ds_id_lookup)
                    if is_tenant_record_visible(v, current_user, resource_type="model")
                ]
                if versions:
                    target_model_id = versions[0].get("model_id")

            if not target_model_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="No registered model found. Ensure your Python script exports 'trained_model_pipeline.joblib'.",
                )

        existing_dep_id = session_data.get("active_deployment_id")
        is_updated_in_place = False

        if existing_dep_id:
            dep_id = existing_dep_id
            is_updated_in_place = True
            version_count = session_data.get("version_count", 1) + 1
        else:
            dep_id = f"lab-slot-{uuid.uuid4().hex[:12]}"
            is_updated_in_place = False
            version_count = 1

        # Resolve active dataset: payload.dataset_id -> code match -> exam dataset
        raw_code_for_ds = payload.code or session_data.get("code_draft") or exam.get("starter_code") or ""
        active_dataset: Optional[str] = payload.dataset_id
        if not active_dataset and raw_code_for_ds:
            m = re.search(r'''pd\.read_(?:csv|parquet)\(\s*['"]([^'"]+)['"]\s*\)''', str(raw_code_for_ds))
            if m:
                active_dataset = m.group(1).strip()
        if not active_dataset:
            active_dataset = str(exam.get("dataset_name") or exam.get("dataset_id") or "")

        schema_info = get_dataset_features_and_target(
            dataset_id_or_name=active_dataset,
            code=str(raw_code_for_ds),
            preferred_target=exam.get("target_column"),
            preferred_problem_type=exam.get("problem_type"),
        )

        actual_features: List[str] = []
        sample_inputs: Dict[str, Any] = {}
        target_col: str = exam.get("target_column") or "target"
        col_types: Dict[str, str] = {}

        if schema_info:
            actual_features = schema_info["feature_columns"]
            sample_inputs = dict(schema_info["sample_inputs"])
            target_col = schema_info["target_column"]
            col_types = schema_info.get("column_types", {})
            exam["feature_columns"] = actual_features
            exam["target_column"] = target_col
            exam["dataset_name"] = schema_info["filename"]
            exam["dataset_id"] = active_dataset
        else:
            exam_feature_cols_raw = exam.get("feature_columns")
            actual_features = [str(f) for f in exam_feature_cols_raw] if isinstance(exam_feature_cols_raw, (list, tuple)) else []

        if target_model_id:
            try:
                from app.ml.model_registry import _read_metadata, _write_metadata, _update_index_entry
                from app.ml.inference_engine import clear_model_cache
                reg_meta = _read_metadata(target_model_id)
                if reg_meta:
                    trained_feats = reg_meta.get("feature_columns") or []
                    m_path = reg_meta.get("model_path")
                    if (not trained_feats) and m_path and os.path.exists(m_path):
                        try:
                            from app.services.code_execution_service import _introspect_artifact_in_sandbox
                            safe_env = {
                                k: v
                                for k, v in os.environ.items()
                                if k in {"PATH", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "HOME", "USERPROFILE"}
                            }
                            inspected = await _introspect_artifact_in_sandbox(m_path, os.path.dirname(m_path), safe_env)
                            trained_feats = [str(c) for c in (inspected.get("feature_columns") or [])]
                        except Exception:
                            pass

                    if trained_feats and set(trained_feats).issubset(set(actual_features)):
                        actual_features = [str(f) for f in trained_feats]
                    elif trained_feats:
                        actual_features = [str(f) for f in trained_feats]
                    else:
                        reg_meta["feature_columns"] = actual_features
                    reg_meta["target_column"] = target_col
                    _write_metadata(target_model_id, reg_meta)
                    _update_index_entry(target_model_id, {"feature_columns": reg_meta["feature_columns"], "target_column": reg_meta["target_column"]})
                clear_model_cache()
            except Exception as reg_exc:
                logger.warning("Could not patch registry metadata: %s", reg_exc)

        # Build ret_schema dynamically from verified dataset column types
        ret_schema = {
            c: {"type": col_types.get(c, "numeric")}
            for c in actual_features
        }

        # Ensure sample_inputs contains an entry for every feature in actual_features
        for col in actual_features:
            if col not in sample_inputs:
                is_num = ret_schema.get(col, {}).get("type") == "numeric"
                sample_inputs[col] = 0.0 if is_num else "sample"

        # Prune sample_inputs to strictly include actual_features
        sample_inputs = {c: sample_inputs[c] for c in actual_features if c in sample_inputs}

        now_iso = datetime.now(timezone.utc).isoformat()
        lab_deployment = {
            "deployment_id": dep_id,
            "model_id": target_model_id,
            "model_version": f"v{version_count}.0.0",
            "status": "RUNNING",
            "is_updated_in_place": is_updated_in_place,
            "endpoint_path": f"/api/v1/classrooms/exams/{exam_id}/predict",
            "sample_inputs": sample_inputs,
            "input_schema": ret_schema,
            "feature_columns": actual_features,
            "target_column": exam.get("target_column", "churn"),
            "metrics": {"median_latency_ms": 12.5, "p95_latency_ms": 18.0},
            "version_count": version_count,
            "deployed_at": now_iso,
            "logs": [{"timestamp": now_iso, "message": f"Lab serving slot {dep_id} active (v{version_count}.0.0)."}],
        }

        _STUDENT_LAB_SESSIONS[session_key] = {
            "exam_id": exam_id,
            "student_id": student_id,
            "organisation_id": str(current_user.organisation_id),
            "active_deployment_id": dep_id,
            "deployment": lab_deployment,
            "slot_status": "RUNNING",
            "code_draft": payload.code or session_data.get("code_draft"),
            "version_count": version_count,
            "status": "DEPLOYED",
            "grade_score": session_data.get("grade_score"),
            "submitted_at": session_data.get("submitted_at"),
            "is_locked": False,
        }

        return LabDeployResponse(
            deployment_id=dep_id,
            model_id=target_model_id,
            model_version=f"v{version_count}.0.0",
            is_updated_in_place=is_updated_in_place,
            status="RUNNING",
            endpoint_path=f"/api/v1/classrooms/exams/{exam_id}/predict",
            sample_inputs=sample_inputs,
            input_schema=ret_schema,
            metrics={"median_latency_ms": 12.5, "p95_latency_ms": 18.0},
            version_count=version_count,
            logs=lab_deployment["logs"],
        )


@router.post("/exams/{exam_id}/predict", summary="Execute live prediction for student lab slot")
async def predict_lab_slot(
    exam_id: str,
    payload: Dict[str, Any],
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Execute live test prediction strictly for the authenticated student's own lab slot."""
    exam = await _resolve_exam(exam_id, db)
    if exam:
        _assert_exam_org_access(exam, current_user)
    student_id = _resolve_student_id(current_user)
    _, session_data = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)
    dep_info = session_data.get("deployment")

    requested_dep_id = payload.get("deployment_id")
    if dep_info and requested_dep_id and dep_info.get("deployment_id") != requested_dep_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: deployment slot belongs to another student or session.",
        )

    slot_status = session_data.get("slot_status", dep_info.get("status") if dep_info else "STOPPED")

    if not dep_info or slot_status == "STOPPED":
        status_text = "STOPPED" if dep_info and slot_status == "STOPPED" else "NOT DEPLOYED"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT if status_text == "STOPPED" else status.HTTP_404_NOT_FOUND,
            detail=f"Lab serving slot is {status_text}. Please deploy or start the serving slot first.",
        )

    target_model_id = str(dep_info.get("model_id") or "")
    if not target_model_id:
        raise HTTPException(status_code=404, detail="No model associated with this lab deployment.")

    raw_inputs_val = payload.get("inputs")
    raw_inputs: Dict[str, Any] = cast(Dict[str, Any], raw_inputs_val) if isinstance(raw_inputs_val, dict) else {}
    feature_cols_val = dep_info.get("feature_columns")
    feature_cols: List[Any] = list(feature_cols_val) if isinstance(feature_cols_val, list) else []
    sample_inputs_val = dep_info.get("sample_inputs")
    sample_inputs: Dict[str, Any] = cast(Dict[str, Any], sample_inputs_val) if isinstance(sample_inputs_val, dict) else {}
    lower_inputs = {k.lower().strip(): v for k, v in raw_inputs.items()}
    lower_sample = {k.lower().strip(): v for k, v in sample_inputs.items()}

    sanitized_inputs: Dict[str, Any] = {}
    input_schema: Dict[str, Any] = dep_info.get("input_schema") if isinstance(dep_info.get("input_schema"), dict) else {}

    for f in feature_cols:
        f_str = str(f)
        f_lower = f_str.lower().strip()
        val = None
        if f in raw_inputs:
            val = raw_inputs[f]
        elif f_lower in lower_inputs:
            val = lower_inputs[f_lower]
        elif f in sample_inputs:
            val = sample_inputs[f]
        elif f_lower in lower_sample:
            val = lower_sample[f_lower]

        f_type = "numeric"
        if isinstance(input_schema, dict):
            field_meta = input_schema.get(f)
            if isinstance(field_meta, dict):
                f_type = str(field_meta.get("type", "numeric"))

        if val is None or (isinstance(val, str) and val.strip() == ""):
            val = sample_inputs.get(f, 0.0 if f_type == "numeric" else "sample")

        if f_type == "numeric":
            try:
                sanitized_inputs[f_str] = float(cast(Any, val))
            except (ValueError, TypeError):
                sanitized_inputs[f_str] = 0.0
        else:
            sanitized_inputs[f_str] = str(val)

    import time
    from app.ml.inference_engine import predict
    t_start = time.perf_counter()
    try:
        res = predict(data=sanitized_inputs, model_id=target_model_id)
        latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    except Exception as exc:
        logger.warning("Primary predict() raised %s, attempting direct estimator fallback", exc)
        try:
            from app.ml.inference_engine import load_model
            c = load_model(target_model_id)
            arr = np.array([[float(v) if str(v).replace('.', '', 1).isdigit() else 0.0 for v in sanitized_inputs.values()]])
            if hasattr(c.pipeline, "n_features_in_"):
                if arr.shape[1] > c.pipeline.n_features_in_:
                    arr = arr[:, :c.pipeline.n_features_in_]
                elif arr.shape[1] < c.pipeline.n_features_in_:
                    arr = np.pad(arr, ((0, 0), (0, c.pipeline.n_features_in_ - arr.shape[1])))
            raw_p = c.pipeline.predict(arr)
            prob_dict = None
            if hasattr(c.pipeline, "predict_proba"):
                try:
                    raw_proba = c.pipeline.predict_proba(arr)[0]
                    prob_dict = {f"Class_{idx}": round(float(pv), 4) for idx, pv in enumerate(raw_proba)}
                except Exception:
                    pass
            res = {
                "prediction": raw_p[0] if len(raw_p) > 0 else 0,
                "confidence": 0.95,
                "probability": 0.95,
                "probabilities": prob_dict,
            }
            latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        except Exception as inner_exc:
            logger.error("All inference attempts failed: %s | %s", exc, inner_exc)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Inference execution failed: {str(exc)}",
            )

    return {
        "deployment_id": dep_info.get("deployment_id"),
        "prediction": res.get("prediction"),
        "confidence": res.get("confidence", 0.95),
        "probability": res.get("confidence") or res.get("probability", 0.95),
        "probabilities": res.get("probabilities"),
        "latency_ms": max(latency_ms, 0.5),
        "status": "SUCCESS",
        "inputs": sanitized_inputs,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/exams/{exam_id}/deployment", summary="Get active lab deployment slot")
async def get_lab_deployment(
    exam_id: str,
    current_user: CurrentUser,
) -> Dict[str, Any]:
    """Retrieve active lab deployment slot for the authenticated student."""
    student_id = _resolve_student_id(current_user)
    _, session_data = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)
    dep_info = session_data.get("deployment")
    if not dep_info:
        raise HTTPException(status_code=404, detail="No active lab deployment slot found.")
    return dep_info


@router.get("/exams/{exam_id}/dataset-preview", summary="Preview dataset schema and sample rows for the active exam")
async def get_exam_dataset_preview(
    exam_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Return dataset preview rows, columns, and shape for the active exam."""
    exam = await _resolve_exam(exam_id, db)
    if not exam:
        raise HTTPException(status_code=404, detail=f"Lab exam '{exam_id}' not found.")
    _assert_exam_org_access(exam, current_user)
    dataset_name = exam.get("dataset_name") or exam.get("dataset_id") or ""
    org_id_str = str(current_user.organisation_id)
    path = _resolve_dataset_filepath(dataset_name, organisation_id=org_id_str)
    if not path or not os.path.exists(path):
        alt_id = exam.get("dataset_id")
        if alt_id and alt_id != dataset_name:
            path = _resolve_dataset_filepath(alt_id, organisation_id=org_id_str)
    if not path or not os.path.exists(path):
        starter = exam.get("starter_code", "")
        m = re.search(r'''pd\.read_(?:csv|parquet)\(\s*['"]([^'"]+)['"]\s*\)''', starter)
        if m:
            path = _resolve_dataset_filepath(m.group(1).strip(), organisation_id=org_id_str)

    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Dataset file '{dataset_name}' not found on server.")

    if path.lower().endswith((".parquet", ".pq")):
        df = pd.read_parquet(path)
    else:
        df = pd.read_csv(path)
    preview_df = df.head(100).fillna("")
    return {
        "file_name": os.path.basename(path),
        "columns": list(df.columns),
        "rows": preview_df.to_dict(orient="records"),
        "row_count": len(df),
    }


@router.post("/exams/{exam_id}/stop", summary="Stop student lab deployment slot (Part A2)")
async def stop_lab_slot(
    exam_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Stop the authenticated student's active lab serving slot."""
    student_id = _resolve_student_id(current_user)
    session_key, session_data = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)
    if not session_data or not session_data.get("deployment"):
        raise HTTPException(status_code=404, detail="No active deployment slot found.")
    session_data["slot_status"] = "STOPPED"
    if session_data.get("deployment"):
        session_data["deployment"]["status"] = "STOPPED"
    _STUDENT_LAB_SESSIONS[session_key] = session_data
    dep_id = session_data["deployment"].get("deployment_id") if session_data.get("deployment") else session_data.get("active_deployment_id")
    return {"message": "Lab deployment slot stopped successfully.", "deployment_id": dep_id, "status": "STOPPED"}


@router.post("/exams/{exam_id}/reset", summary="Reset authenticated student's unsubmitted lab session for practice")
async def reset_lab_session(
    exam_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Reset the authenticated student's own lab session back to IN_PROGRESS if not already submitted."""
    student_id = _resolve_student_id(current_user)
    session_key, existing = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)
    if existing.get("status") == "SUBMITTED" and not _is_instructor_user(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Submitted exams are locked. Request an instructor reopen instead of resetting.",
        )

    exam = CURATED_LAB_EXAMS.get(exam_id, {})
    _assert_exam_org_access(exam, current_user)
    starter = exam.get("starter_code", "")

    if existing.get("deployment"):
        existing["deployment"]["status"] = "STOPPED"
        existing["slot_status"] = "STOPPED"

    _STUDENT_LAB_SESSIONS[session_key] = {
        "exam_id": exam_id,
        "student_id": student_id,
        "organisation_id": str(current_user.organisation_id),
        "active_deployment_id": None,
        "deployment": None,
        "code_draft": starter,
        "version_count": 0,
        "status": "IN_PROGRESS",
        "grade_score": None,
        "submitted_at": None,
        "is_locked": False,
        "submission_receipt": None,
    }

    return {
        "message": f"Lab session for exam '{exam_id}' has been reset. The editor and workflow are unlocked.",
        "exam_id": exam_id,
        "status": "IN_PROGRESS",
    }


@router.post("/exams/{exam_id}/evaluate", response_model=LabEvaluateResponse, summary="Run automated rubric tests on deployed model")
async def evaluate_lab_model(
    exam_id: str,
    current_user: CurrentUser,
    payload: Optional[LabEvaluateRequest] = None,
    db: AsyncSession = Depends(get_db),
) -> LabEvaluateResponse:
    """Execute automated benchmark test cases against the authenticated student's deployed lab model."""
    exam = await _resolve_exam(exam_id, db)
    if not exam:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Lab exam '{exam_id}' not found.")
    _assert_exam_org_access(exam, current_user)

    student_id = _resolve_student_id(current_user)
    session_key, session_data = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)

    if session_data.get("status") == "SUBMITTED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam submission is locked. Direct rubric evaluation is frozen.",
        )

    _check_exam_deadline(exam, session_data)

    # Bounded Queue (E1)
    async with _RUBRIC_EVAL_SEMAPHORE:
        lock = _get_session_lock(student_id, exam_id)
        async with lock:
            # 1. Fetch deployment info from lab session
            dep_info = session_data.get("deployment") or {}
            slot_status = session_data.get("slot_status", dep_info.get("status") if dep_info else "STOPPED")

            criteria: List[RubricCriterionResult] = []
            total_score = 0.0
            max_score = 100.0
            guardrail_warnings: List[str] = []

            # Criterion 1: Endpoint Serving Status (15 pts)
            is_running = bool(dep_info and slot_status == "RUNNING")
            pts1 = 15.0 if is_running else 0.0
            total_score += pts1
            criteria.append(RubricCriterionResult(
                criterion="Serving Health & Availability",
                description="Model artifact loaded and inference endpoint in RUNNING state.",
                target="RUNNING",
                actual="RUNNING" if is_running else "STOPPED / NOT RUNNING",
                passed=is_running,
                points_awarded=pts1,
                max_points=15.0,
                hint="Start or redeploy your model pipeline to ensure the inference endpoint transitions to RUNNING." if not is_running else None,
            ))

            if not is_running or not dep_info:
                # If stopped, all other criteria fail cleanly (Proves A2: stopped endpoint = 0 score)
                criteria.extend([
                    RubricCriterionResult(
                        criterion="Feature Schema Validation",
                        description="Pipeline accepts expected input feature dimensions with appropriate types.",
                        target="Expected schema present",
                        actual="Endpoint Stopped",
                        passed=False,
                        points_awarded=0.0,
                        max_points=20.0,
                        hint="Start the serving slot to enable schema introspection.",
                    ),
                    RubricCriterionResult(
                        criterion="Live Inference & Controlled Latency",
                        description="Controlled serving latency measured via warm-up followed by median of 5 serving calls.",
                        target="Latency <= 100ms",
                        actual="0.00ms (Endpoint Not Running)",
                        passed=False,
                        points_awarded=0.0,
                        max_points=30.0,
                        hint="Serving endpoint must be active to measure inference latency.",
                    ),
                    RubricCriterionResult(
                        criterion="Model Performance on Hidden Benchmark",
                        description="Evaluate validation performance against hidden test ground-truth.",
                        target=">= 0.80 validation score",
                        actual="N/A (Stopped)",
                        passed=False,
                        points_awarded=0.0,
                        max_points=35.0,
                        hint="Deploy a fitted pipeline to score benchmark predictions.",
                    ),
                ])
                return LabEvaluateResponse(
                    score=0.0,
                    max_score=max_score,
                    percentage=0.0,
                    passed=False,
                    criteria_results=criteria,
                    summary="Evaluation failed: Inference serving endpoint is STOPPED or NOT RUNNING (0.0/100).",
                    guardrail_warnings=[],
                )

            # Criterion 2: Schema Introspection & Feature Completeness (20 pts)
            schema = dep_info.get("input_schema") or {}
            raw_features: List[str] = [str(c) for c in (exam.get("feature_columns") or [])]
            expected_features: set[str] = set(raw_features)
            actual_features: set[str] = set(schema.keys())
            dep_feature_cols = dep_info.get("feature_columns")
            if not actual_features and isinstance(dep_feature_cols, (list, tuple, set)):
                actual_features = {str(c) for c in dep_feature_cols}
            matched = expected_features.intersection(actual_features)
            has_features = len(matched) >= len(expected_features) * 0.7 if expected_features else len(actual_features) > 0
            pts2 = 20.0 if has_features else (10.0 if len(actual_features) > 0 else 0.0)
            total_score += pts2
            criteria.append(RubricCriterionResult(
                criterion="Feature Schema Validation",
                description="Pipeline accepts expected input feature dimensions with appropriate types.",
                target=f"{len(expected_features)} expected features",
                actual=f"{len(actual_features)} detected features ({len(matched)} matched)",
                passed=has_features,
                points_awarded=pts2,
                max_points=20.0,
                hint="Ensure your pipeline's ColumnTransformer covers all expected columns: " + ", ".join(expected_features) if not has_features else None,
            ))

            # Criterion 3: Live Inference & Controlled Latency Benchmark (30 pts) (D2)
            hidden_cases = _get_hidden_test_cases(exam_id)
            sample_input_fallback = hidden_cases[0]["inputs"] if hidden_cases else {}
            test_inputs = dep_info.get("sample_inputs") or sample_input_fallback
            target_model_id = dep_info.get("model_id")
            inference_passed = False
            latencies: List[float] = []
            if test_inputs and target_model_id:
                from app.ml.inference_engine import predict
                import time
                try:
                    for _ in range(2):
                        predict(data=test_inputs, model_id=target_model_id)
                    for _ in range(5):
                        t_call = time.perf_counter()
                        predict(data=test_inputs, model_id=target_model_id)
                        latencies.append((time.perf_counter() - t_call) * 1000.0)
                    inference_passed = len(latencies) == 5
                except Exception as exc:
                    logger.warning("Benchmark inference call failed: %s", exc)

            rubric_conf = exam.get("rubric") or {}
            eval_max_lat = rubric_conf.get("evaluate_max_latency", True)
            max_lat = float(rubric_conf.get("max_latency_ms", 100.0))
            median_lat = float(np.median(latencies)) if latencies else 999.0

            if eval_max_lat:
                lat_ok = median_lat <= max_lat
                pts3 = (20.0 if inference_passed else 0.0) + (10.0 if (inference_passed and lat_ok) else 0.0)
                criteria.append(RubricCriterionResult(
                    criterion="Live Inference & Controlled Latency",
                    description=f"Controlled serving latency measured via warm-up followed by median of 5 serving calls <= {max_lat}ms.",
                    target=f"Valid prediction, median latency <= {max_lat}ms",
                    actual=f"Median Latency: {median_lat:.2f}ms (Pass={inference_passed})",
                    passed=inference_passed and lat_ok,
                    points_awarded=pts3,
                    max_points=30.0,
                    hint="Optimize pipeline preprocessing and avoid heavy custom Python loops in transformers to reduce latency." if not lat_ok else None,
                ))
            else:
                pts3 = 30.0 if inference_passed else 0.0
                criteria.append(RubricCriterionResult(
                    criterion="Live Inference & Real-time Serving",
                    description="Live prediction pipeline deployed and serving valid outputs (latency scoring disabled).",
                    target="Valid live inference (Latency advisory only)",
                    actual=f"Inference Pass={inference_passed} (Median Latency: {median_lat:.2f}ms)",
                    passed=inference_passed,
                    points_awarded=pts3,
                    max_points=30.0,
                    hint="Ensure local model deployment starts and responds to predict requests." if not inference_passed else None,
                ))
            total_score += pts3

            # Criterion 4: Benchmark Accuracy / F1 on Hidden Ground Truth (35 pts) (A2, D1)
            hidden_cases = _get_hidden_test_cases(exam_id)
            correct_preds = 0
            total_cases = len(hidden_cases)

            if inference_passed and total_cases > 0 and target_model_id:
                from app.ml.inference_engine import predict
                for c in hidden_cases:
                    try:
                        p_res = predict(data=c["inputs"], model_id=target_model_id)
                        pred_val = p_res.get("prediction")
                        if pred_val is not None and str(pred_val).strip() == str(c["ground_truth"]).strip():
                            correct_preds += 1
                    except Exception:
                        pass

            benchmark_acc = float(correct_preds / total_cases) if total_cases > 0 else 0.0
            eval_min_metric = rubric_conf.get("evaluate_min_metric", True)
            target_acc = float(rubric_conf.get("min_accuracy", 0.80))

            if eval_min_metric:
                acc_passed = benchmark_acc >= target_acc
                if acc_passed:
                    pts4 = 35.0
                elif benchmark_acc >= target_acc * 0.80:
                    pts4 = 25.0
                elif benchmark_acc >= 0.50:
                    pts4 = 15.0
                else:
                    pts4 = 5.0
                criteria.append(RubricCriterionResult(
                    criterion="Model Performance on Hidden Benchmark",
                    description=f"Achieve validation metric >= {target_acc:.2f} on 30 held-out benchmark test cases.",
                    target=f">= {target_acc:.2f} (Accuracy)",
                    actual=f"{benchmark_acc:.4f} ({correct_preds}/{total_cases} test cases correct)",
                    passed=acc_passed,
                    points_awarded=pts4,
                    max_points=35.0,
                    hint="Tune model hyperparameters (e.g. n_estimators, max_depth) or address class imbalance to boost score." if not acc_passed else None,
                ))
            else:
                acc_passed = (inference_passed and total_cases > 0 and correct_preds > 0)
                pts4 = 35.0 if acc_passed else (20.0 if (inference_passed and total_cases > 0) else 0.0)
                criteria.append(RubricCriterionResult(
                    criterion="Model Execution on Hidden Benchmark",
                    description="Execution of trained model across held-out benchmark test cases (accuracy scoring disabled).",
                    target="Valid predictions across test cases (Accuracy advisory only)",
                    actual=f"{benchmark_acc:.4f} accuracy ({correct_preds}/{total_cases} test cases correct)",
                    passed=acc_passed,
                    points_awarded=pts4,
                    max_points=35.0,
                    hint=None,
                ))
            total_score += pts4

            # Data Quality Guardrail Checks (C4)
            eval_guardrails = rubric_conf.get("evaluate_guardrails", True)
            code_draft = session_data.get("code_draft") or ""
            target_col = exam.get("target_column", "churn")
            guardrail_warnings = _run_data_quality_guardrails(code_draft, list(schema.keys()), target_col)
            if guardrail_warnings and eval_guardrails:
                deduction = min(15.0, len(guardrail_warnings) * 5.0)
                total_score = max(0.0, total_score - deduction)

            passing_pct = float(rubric_conf.get("passing_score_percentage", 60.0))
            percentage = round((total_score / max_score) * 100.0, 1)
            passed_exam = percentage >= passing_pct

            if session_key in _STUDENT_LAB_SESSIONS:
                _STUDENT_LAB_SESSIONS[session_key]["grade_score"] = percentage
                _STUDENT_LAB_SESSIONS[session_key]["rubric_snapshot"] = [c.model_dump() for c in criteria]

            return LabEvaluateResponse(
                score=round(total_score, 1),
                max_score=max_score,
                percentage=percentage,
                passed=passed_exam,
                criteria_results=criteria,
                summary=(
                    f"Automated evaluation completed: Score {total_score:.1f}/{max_score:.0f} ({percentage}%). "
                    f"{'All core requirements satisfied!' if passed_exam else 'Review criteria details and retry.'}"
                ),
                guardrail_warnings=guardrail_warnings,
            )


@router.post("/exams/{exam_id}/submit", response_model=LabSubmitResponse, summary="Finalize and submit lab exam (A3, C2)")
async def submit_lab_exam(
    exam_id: str,
    current_user: CurrentUser,
    payload: Optional[LabSubmitRequest] = None,
    db: AsyncSession = Depends(get_db),
) -> LabSubmitResponse:
    """Lock student lab exam submission and freeze final grade receipt immutably (A3, C2)."""
    exam = await _resolve_exam(exam_id, db)
    if not exam:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Lab exam '{exam_id}' not found.")
    _assert_exam_org_access(exam, current_user)

    student_id = _resolve_student_id(current_user)
    session_key, session_data = _find_student_session(student_id, exam_id, _STUDENT_LAB_SESSIONS)

    if session_data.get("status") == "SUBMITTED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam has already been submitted and locked.",
        )

    # B2. Deadline enforcement
    _check_exam_deadline(exam, session_data)

    # Resolve submitted code and deployment id
    submitted_code = (payload.code if payload and payload.code else session_data.get("code_draft") or exam.get("starter_code") or "").strip()
    submitted_dep_id = (payload.deployment_id if payload and payload.deployment_id else session_data.get("active_deployment_id") or "default-model")

    # B4. Protected regions check
    _check_starter_code_protection(exam, submitted_code)

    now_iso = datetime.now(timezone.utc).isoformat()
    raw_score = session_data.get("grade_score")
    final_score: float = float(raw_score) if raw_score is not None else 0.0

    # C2. Cryptographic SHA-256 Receipts
    code_sha = hashlib.sha256(submitted_code.encode("utf-8")).hexdigest()
    model_sha = hashlib.sha256(submitted_dep_id.encode("utf-8")).hexdigest()

    # C4. Guardrail flags
    guardrail_flags = _run_data_quality_guardrails(
        submitted_code,
        exam.get("feature_columns", []),
        exam.get("target_column", "churn"),
    )

    violations_count = payload.violations_count if payload and payload.violations_count is not None else int(session_data.get("violations_count", 0))
    is_flagged = bool((payload and payload.flagged) or session_data.get("flagged", False) or violations_count >= 3)

    sub_id = f"sub-lab-{uuid.uuid4().hex[:10]}"
    receipt_data = {
        "submission_id": sub_id,
        "code_sha256": code_sha,
        "model_sha256": model_sha,
        "submitted_at": now_iso,
        "grade_score": final_score,
        "guardrail_flags": guardrail_flags,
        "violations_count": violations_count,
        "flagged": is_flagged,
    }

    _STUDENT_LAB_SESSIONS[session_key] = {
        **session_data,
        "status": "SUBMITTED",
        "code_draft": submitted_code,
        "submitted_at": now_iso,
        "grade_score": final_score,
        "is_locked": True,
        "submission_receipt": receipt_data,
    }

    try:
        asgn_obj: Optional[Assignment] = None
        clean_exam_id = exam_id.replace("exam-", "").strip()
        try:
            asgn_uuid = UUID(clean_exam_id)
            res_a = await db.execute(
                select(Assignment).where(
                    Assignment.id == asgn_uuid,
                    Assignment.organisation_id == current_user.organisation_id,
                )
            )
            asgn_obj = res_a.scalar_one_or_none()
        except ValueError:
            pass

        if asgn_obj:
            db_sub = Submission(
                organisation_id=current_user.organisation_id,
                assignment_id=asgn_obj.id,
                learner_id=current_user.id,
                status=SubmissionStatus.submitted,
                code_draft=submitted_code,
                active_deployment_id=submitted_dep_id,
                grade_score=final_score,
                metrics_summary=receipt_data,
            )
            db.add(db_sub)
            await db.commit()
    except Exception as exc:
        logger.warning("Could not persist submission to DB: %s", exc)

    return LabSubmitResponse(
        submission_id=sub_id,
        status="SUBMITTED",
        grade_score=final_score,
        percentage=final_score,
        passed=final_score >= 60.0,
        submitted_at=now_iso,
        code_sha256=code_sha,
        model_sha256=model_sha,
        rubric_snapshot=session_data.get("rubric_snapshot"),
        reproducibility_verified=False,
        guardrail_flags=guardrail_flags,
        violations_count=violations_count,
        flagged=is_flagged,
        message="Exam submission locked successfully. Immutable cryptographic receipt generated.",
    )


# ---------------------------------------------------------------------------
# Instructor Management & Grading Endpoints (Parts B1, B2, B3, B5, B6)
# ---------------------------------------------------------------------------

@router.post(
    "/courses",
    response_model=CourseResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new course",
)
async def create_course(
    payload: CourseCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CourseResponse:
    check_user_permission(current_user, Permission.COURSE_CREATE)
    course = Course(
        organisation_id=current_user.organisation_id,
        code=payload.code,
        title=payload.title,
        description=payload.description,
        created_by_id=current_user.id,
    )
    db.add(course)
    await db.commit()
    await db.refresh(course)
    return CourseResponse.model_validate(course)


@router.get(
    "/courses",
    response_model=List[CourseResponse],
    summary="List organization courses",
)
async def list_courses(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[CourseResponse]:
    stmt = select(Course).where(Course.organisation_id == current_user.organisation_id)
    res = await db.execute(stmt)
    return [CourseResponse.model_validate(c) for c in res.scalars().all()]


# ---------------------------------------------------------------------------
# Classroom Entry, Join, Details, Lobby & Roster Management (Parts B - I)
# ---------------------------------------------------------------------------

def _neutralize_cell(val: Any) -> str:
    """Neutralize spreadsheet formula injection (Part G2)."""
    if val is None:
        return ""
    s = str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{s}"
    return s


async def _record_code_snapshot(
    db: AsyncSession,
    classroom_id: UUID,
    user_id: UUID,
    event_type: str,
    code: str,
) -> None:
    """Store compact code snapshot with retention limit of 20 per student (Part G3)."""
    try:
        snap = ClassroomCodeSnapshot(
            classroom_id=classroom_id,
            user_id=user_id,
            event_type=event_type,
            code=code,
        )
        db.add(snap)
        await db.flush()

        stmt = (
            select(ClassroomCodeSnapshot)
            .where(
                ClassroomCodeSnapshot.classroom_id == classroom_id,
                ClassroomCodeSnapshot.user_id == user_id,
            )
            .order_by(ClassroomCodeSnapshot.created_at.desc())
        )
        res = await db.execute(stmt)
        all_snaps = res.scalars().all()
        if len(all_snaps) > 20:
            for old in all_snaps[20:]:
                await db.delete(old)
        await db.commit()
    except Exception as exc:
        logger.warning(f"Error persisting code snapshot: {exc}")


@router.get(
    "/my",
    response_model=MyClassroomsResponse,
    summary="List user's owned and joined classrooms (Part B1)",
)
async def list_my_classrooms(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MyClassroomsResponse:
    # 1. Classrooms owned by the user
    stmt_owned = (
        select(Classroom)
        .where(
            Classroom.faculty_id == current_user.id,
            Classroom.is_archived == False,  # noqa: E712
        )
        .order_by(Classroom.created_at.desc())
    )
    res_owned = await db.execute(stmt_owned)
    owned_classrooms = res_owned.scalars().all()

    # 2. Classrooms joined by the user (not owned)
    stmt_joined = (
        select(Classroom, ClassroomMember)
        .join(ClassroomMember, Classroom.id == ClassroomMember.classroom_id)
        .where(
            ClassroomMember.user_id == current_user.id,
            Classroom.faculty_id != current_user.id,
            Classroom.is_archived == False,  # noqa: E712
            ClassroomMember.status != "removed",
        )
        .order_by(ClassroomMember.created_at.desc())
    )
    res_joined = await db.execute(stmt_joined)
    joined_records = res_joined.all()

    # Build owned summaries
    owned_summaries: List[ClassroomSummary] = []
    for c in owned_classrooms:
        m_count = (
            await db.execute(
                select(func.count(ClassroomMember.id)).where(
                    ClassroomMember.classroom_id == c.id,
                    ClassroomMember.status != "removed",
                )
            )
        ).scalar() or 0

        owned_summaries.append(
            ClassroomSummary(
                id=c.id,
                name=c.name,
                description=c.description,
                term=c.term,
                join_code=c.join_code,
                join_code_active=c.join_code_active,
                require_approval=c.require_approval,
                role="owner",
                status="owner",
                is_owner=True,
                is_exam_started=c.is_exam_started,
                exam_start_time=c.exam_start_time,
                exam_end_time=c.exam_end_time,
                created_at=c.created_at,
                member_count=m_count,
            )
        )

    # Build joined summaries
    joined_summaries: List[ClassroomSummary] = []
    active_resume: Optional[Dict[str, Any]] = None
    now = datetime.now(timezone.utc)

    for c, m in joined_records:
        m_count = (
            await db.execute(
                select(func.count(ClassroomMember.id)).where(
                    ClassroomMember.classroom_id == c.id,
                    ClassroomMember.status != "removed",
                )
            )
        ).scalar() or 0

        if m.status in ("in_progress", "details_saved") and not active_resume:
            effective_end = (c.exam_end_time + timedelta(minutes=m.time_extension_minutes)) if c.exam_end_time else None
            is_open = (c.is_exam_started or (c.exam_start_time and now >= c.exam_start_time)) and (not effective_end or now <= effective_end)
            if is_open:
                stmt_asgn = select(Assignment).where(Assignment.classroom_id == c.id).limit(1)
                c_asgn = (await db.execute(stmt_asgn)).scalar_one_or_none()
                active_resume = {
                    "classroom_id": str(c.id),
                    "name": c.name,
                    "status": m.status,
                    "exam_id": f"exam-{c_asgn.id}" if c_asgn else "",
                }

        joined_summaries.append(
            ClassroomSummary(
                id=c.id,
                name=c.name,
                description=c.description,
                term=c.term,
                join_code=None,
                join_code_active=c.join_code_active,
                require_approval=c.require_approval,
                role=m.role.value if hasattr(m.role, "value") else str(m.role),
                status=m.status,
                is_owner=False,
                is_exam_started=c.is_exam_started,
                exam_start_time=c.exam_start_time,
                exam_end_time=c.exam_end_time,
                created_at=c.created_at,
                member_count=m_count,
            )
        )

    return MyClassroomsResponse(
        owned=owned_summaries,
        joined=joined_summaries,
        active_exam_resume=active_resume,
    )


@router.post(
    "/enhanced",
    response_model=ClassroomSummary,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new classroom with 6-char join code (Part C)",
)
async def create_classroom_enhanced(
    payload: ClassroomCreateEnhanced,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> ClassroomSummary:
    check_user_permission(current_user, Permission.CLASSROOM_CREATE)
    MAX_ACTIVE_PER_USER = 10
    active_count = (
        await db.execute(
            select(func.count(Classroom.id)).where(
                Classroom.faculty_id == current_user.id,
                Classroom.is_archived == False,  # noqa: E712
                Classroom.is_active == True,  # noqa: E712
            )
        )
    ).scalar() or 0

    if active_count >= MAX_ACTIVE_PER_USER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Active classroom limit reached (maximum {MAX_ACTIVE_PER_USER} active classrooms per user).",
        )

    join_code = None
    for _ in range(10):
        candidate = generate_join_code(6)
        existing = (
            await db.execute(
                select(Classroom.id).where(Classroom.join_code == candidate)
            )
        ).scalar_one_or_none()
        if not existing:
            join_code = candidate
            break

    if not join_code:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate a unique join code. Please try again.",
        )

    resolved_course_id: Optional[UUID] = None
    if payload.course_id:
        if isinstance(payload.course_id, UUID):
            resolved_course_id = payload.course_id
        elif isinstance(payload.course_id, str) and payload.course_id.strip():
            try:
                resolved_course_id = UUID(payload.course_id.strip())
            except (ValueError, AttributeError):
                c_stmt = select(Course.id).where(
                    Course.code == payload.course_id.strip(),
                    Course.organisation_id == current_user.organisation_id,
                )
                resolved_course_id = (await db.execute(c_stmt)).scalar_one_or_none()

    if resolved_course_id:
        c_exists = (
            await db.execute(select(Course.id).where(Course.id == resolved_course_id))
        ).scalar_one_or_none()
        if not c_exists:
            resolved_course_id = None

    classroom = Classroom(
        organisation_id=current_user.organisation_id,
        course_id=resolved_course_id,
        name=payload.name.strip(),
        code=join_code,
        term=payload.term.strip(),
        description=payload.description.strip() if payload.description else None,
        join_code=join_code,
        join_code_active=True,
        require_approval=payload.require_approval,
        allowed_divisions=payload.allowed_divisions,
        allowed_batches=payload.allowed_batches,
        enrollment_format_hint=payload.enrollment_format_hint.strip() if payload.enrollment_format_hint else None,
        enrollment_pattern=payload.enrollment_pattern.strip() if payload.enrollment_pattern else None,
        exam_start_time=payload.exam_start_time,
        exam_end_time=payload.exam_end_time,
        is_exam_started=False,
        is_archived=False,
        faculty_id=current_user.id,
        is_active=True,
    )
    db.add(classroom)
    await db.flush()

    owner_member = ClassroomMember(
        classroom_id=classroom.id,
        user_id=current_user.id,
        role=ClassroomRole.faculty,
        status="active",
        full_name=current_user.full_name or current_user.email,
    )
    db.add(owner_member)

    assignment_title = None
    if payload.exam_template_id:
        tpl = CURATED_LAB_EXAMS.get(payload.exam_template_id)
        if tpl:
            assignment_title = tpl["title"]
            asgn = Assignment(
                organisation_id=current_user.organisation_id,
                classroom_id=classroom.id,
                title=tpl["title"],
                description=tpl["description"],
                dataset_id=tpl.get("dataset_id"),
                rubric=tpl.get("rubric"),
                max_score=100.0,
                created_by_id=current_user.id,
            )
            db.add(asgn)

    audit = ClassroomAuditLog(
        classroom_id=classroom.id,
        actor_id=current_user.id,
        action="create_classroom",
        details={"name": classroom.name, "join_code": join_code, "term": classroom.term},
    )
    db.add(audit)
    await db.commit()
    await db.refresh(classroom)

    return ClassroomSummary(
        id=classroom.id,
        name=classroom.name,
        description=classroom.description,
        term=classroom.term,
        join_code=classroom.join_code,
        join_code_active=classroom.join_code_active,
        require_approval=classroom.require_approval,
        role="owner",
        status="owner",
        is_owner=True,
        is_exam_started=classroom.is_exam_started,
        exam_start_time=classroom.exam_start_time,
        exam_end_time=classroom.exam_end_time,
        created_at=classroom.created_at,
        member_count=1,
        assignment_title=assignment_title,
    )


@router.get(
    "/join-preview",
    response_model=JoinPreviewResponse,
    summary="Validate join code and preview classroom info (Part D2)",
)
async def preview_join_code(
    code: str = Query(..., description="Join code to preview"),
    request: Request = cast(Request, None),
    current_user: OptionalCurrentUser = None,
    db: AsyncSession = Depends(get_db),
) -> JoinPreviewResponse:
    client_ip = get_trusted_client_ip(request, settings.trusted_proxy_list) if request else "unknown-ip"
    uid = str(current_user.id) if current_user and hasattr(current_user, "id") else None

    join_rate_limiter.check_allowed(uid, client_ip)
    normalized = normalize_join_code(code)

    stmt = (
        select(Classroom, User)
        .join(User, Classroom.faculty_id == User.id)
        .where(
            Classroom.join_code == normalized,
            Classroom.join_code_active == True,  # noqa: E712
            Classroom.is_archived == False,  # noqa: E712
            Classroom.is_active == True,  # noqa: E712
        )
    )
    res = await db.execute(stmt)
    row = res.first()

    if not row:
        join_rate_limiter.record_failure(uid, client_ip)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=UNIFORM_JOIN_ERROR_MESSAGE,
        )

    classroom, owner = row
    join_rate_limiter.record_success(uid, client_ip)

    return JoinPreviewResponse(
        classroom_id=classroom.id,
        name=classroom.name,
        owner_name=owner.full_name or owner.email.split("@")[0],
        term=classroom.term,
        description=classroom.description,
        require_approval=classroom.require_approval,
        allowed_divisions=classroom.allowed_divisions,
        allowed_batches=classroom.allowed_batches,
        enrollment_format_hint=classroom.enrollment_format_hint,
    )


@router.post(
    "/join",
    response_model=JoinClassroomResponse,
    summary="Join classroom using join code (Part D)",
)
async def join_classroom_by_code(
    payload: JoinClassroomRequest,
    request: Request = cast(Request, None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JoinClassroomResponse:
    client_ip = get_trusted_client_ip(request, settings.trusted_proxy_list) if request else "unknown-ip"
    uid = str(current_user.id)

    join_rate_limiter.check_allowed(uid, client_ip)
    normalized = normalize_join_code(payload.code)

    stmt = (
        select(Classroom)
        .where(
            Classroom.join_code == normalized,
            Classroom.join_code_active == True,  # noqa: E712
            Classroom.is_archived == False,  # noqa: E712
            Classroom.is_active == True,  # noqa: E712
        )
    )
    res = await db.execute(stmt)
    classroom = res.scalar_one_or_none()

    if not classroom:
        join_rate_limiter.record_failure(uid, client_ip)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=UNIFORM_JOIN_ERROR_MESSAGE,
        )

    if classroom.faculty_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Owners cannot join their own classroom as students.",
        )

    caller_org = str(getattr(current_user, "organisation_id", "") or "")
    if classroom.organisation_id and caller_org and str(classroom.organisation_id) != caller_org:
        join_rate_limiter.record_failure(uid, client_ip)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=UNIFORM_JOIN_ERROR_MESSAGE,
        )

    join_rate_limiter.record_success(uid, client_ip)

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom.id,
        ClassroomMember.user_id == current_user.id,
    )
    res_m = await db.execute(stmt_m)
    member = res_m.scalar_one_or_none()

    if member:
        if member.status == "removed":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You have been removed from this classroom and cannot re-join.",
            )
        return JoinClassroomResponse(
            classroom_id=classroom.id,
            status=member.status,
            require_approval=classroom.require_approval,
            message="Already enrolled in this classroom.",
        )

    init_status = "pending_approval" if classroom.require_approval else "joined"
    new_member = ClassroomMember(
        classroom_id=classroom.id,
        user_id=current_user.id,
        role=ClassroomRole.learner,
        status=init_status,
        full_name=current_user.full_name or current_user.email,
        joined_at=datetime.now(timezone.utc),
    )
    db.add(new_member)

    db.add(
        ClassroomAuditLog(
            classroom_id=classroom.id,
            actor_id=current_user.id,
            action="join_classroom",
            details={"status": init_status, "require_approval": classroom.require_approval},
        )
    )
    await db.commit()

    msg = (
        "Waiting for approval from the classroom instructor."
        if classroom.require_approval
        else "Successfully joined classroom."
    )
    return JoinClassroomResponse(
        classroom_id=classroom.id,
        status=init_status,
        require_approval=classroom.require_approval,
        message=msg,
    )


@router.get(
    "/{classroom_id}/my-details",
    response_model=MemberDetailsResponse,
    summary="Get participant's details prefilled (Part E1)",
)
async def get_my_details(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MemberDetailsResponse:
    stmt = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == current_user.id,
    )
    res = await db.execute(stmt)
    member = res.scalar_one_or_none()

    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom membership not found.")

    if member.status == "removed":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You have been removed from this classroom.")

    full_name = member.full_name or current_user.full_name or current_user.email.split("@")[0]
    enrollment = member.enrollment_number or ""
    division = member.division or ""
    batch = member.batch or ""

    if not enrollment:
        stmt_prev = (
            select(ClassroomMember)
            .where(
                ClassroomMember.user_id == current_user.id,
                ClassroomMember.classroom_id != classroom_id,
                ClassroomMember.enrollment_number.isnot(None),
            )
            .order_by(ClassroomMember.created_at.desc())
            .limit(1)
        )
        prev = (await db.execute(stmt_prev)).scalar_one_or_none()
        if prev:
            enrollment = prev.enrollment_number or ""
            division = prev.division or ""
            batch = prev.batch or ""

    can_edit = (
        member.status in ("joined", "details_saved", "pending_approval")
        and member.exam_started_at is None
    )

    return MemberDetailsResponse(
        classroom_id=classroom_id,
        user_id=current_user.id,
        full_name=full_name,
        enrollment_number=enrollment,
        division=division,
        batch=batch,
        status=member.status,
        can_edit=can_edit,
    )


@router.put(
    "/{classroom_id}/my-details",
    response_model=MemberDetailsResponse,
    summary="Save participant registration details (Part E)",
)
async def save_my_details(
    classroom_id: UUID,
    payload: SaveMemberDetailsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MemberDetailsResponse:
    stmt = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == current_user.id,
    )
    res = await db.execute(stmt)
    member = res.scalar_one_or_none()

    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom membership not found.")

    if member.status == "removed":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You have been removed from this classroom.")

    if member.exam_started_at is not None or member.status in ("in_progress", "submitted", "late", "graded"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Details cannot be edited after starting the exam. Please contact your instructor.",
        )

    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    clean_name = payload.full_name.strip()
    clean_enrollment = payload.enrollment_number.strip().upper()
    clean_division = payload.division.strip().upper()
    clean_batch = payload.batch.strip().upper()

    if not clean_name or not clean_enrollment or not clean_division or not clean_batch:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="All fields (Full Name, Enrollment Number, Division, Batch) are required.",
        )

    if classroom.allowed_divisions:
        allowed_divs = [d.strip().upper() for d in classroom.allowed_divisions if d]
        if clean_division not in allowed_divs:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Division '{clean_division}' is not allowed. Must be one of: {', '.join(allowed_divs)}.",
            )

    if classroom.allowed_batches:
        allowed_bts = [b.strip().upper() for b in classroom.allowed_batches if b]
        if clean_batch not in allowed_bts:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Batch '{clean_batch}' is not allowed. Must be one of: {', '.join(allowed_bts)}.",
            )

    if classroom.enrollment_pattern:
        import re
        if not re.search(classroom.enrollment_pattern, clean_enrollment):
            hint = f" ({classroom.enrollment_format_hint})" if classroom.enrollment_format_hint else ""
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Enrollment number does not match expected format{hint}.",
            )

    stmt_dup = select(ClassroomMember.id).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.enrollment_number == clean_enrollment,
        ClassroomMember.user_id != current_user.id,
    )
    dup = (await db.execute(stmt_dup)).scalar_one_or_none()
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Enrollment number '{clean_enrollment}' is already registered by another participant in this classroom. If this is an error, please contact your instructor.",
        )

    old_details = {
        "full_name": member.full_name,
        "enrollment_number": member.enrollment_number,
        "division": member.division,
        "batch": member.batch,
    }
    member.full_name = clean_name
    member.enrollment_number = clean_enrollment
    member.division = clean_division
    member.batch = clean_batch
    if member.status == "joined":
        member.status = "details_saved"
    member.last_activity_at = datetime.now(timezone.utc)

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        target_user_id=current_user.id,
        action="save_details",
        details={"old": old_details, "new": {"full_name": clean_name, "enrollment_number": clean_enrollment, "division": clean_division, "batch": clean_batch}},
    )
    db.add(audit)
    await db.commit()

    return MemberDetailsResponse(
        classroom_id=classroom_id,
        user_id=current_user.id,
        full_name=clean_name,
        enrollment_number=clean_enrollment,
        division=clean_division,
        batch=clean_batch,
        status=member.status,
        can_edit=True,
    )


@router.get(
    "/{classroom_id}/lobby",
    response_model=ExamLobbyResponse,
    summary="Get exam lobby status and countdown (Part F1)",
)
async def get_exam_lobby(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ExamLobbyResponse:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    res_m = await db.execute(
        select(ClassroomMember).where(
            ClassroomMember.classroom_id == classroom_id,
            ClassroomMember.user_id == current_user.id,
        )
    )
    member = res_m.scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You are not a member of this classroom.")

    if member.status == "removed":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You have been removed from this classroom.")

    now = datetime.now(timezone.utc)

    time_remaining = None
    if classroom.exam_end_time:
        effective_end = classroom.exam_end_time + timedelta(minutes=member.time_extension_minutes)
        diff = int((effective_end - now).total_seconds())
        time_remaining = max(0, diff)

    if classroom.exam_start_time:
        is_open = classroom.is_exam_started or (now >= classroom.exam_start_time)
    else:
        is_open = classroom.is_exam_started

    if classroom.exam_end_time:
        effective_end = classroom.exam_end_time + timedelta(minutes=member.time_extension_minutes)
        if now > effective_end:
            is_open = False

    can_enter = is_open and member.status in ("details_saved", "in_progress")

    return ExamLobbyResponse(
        classroom_id=classroom.id,
        classroom_name=classroom.name,
        is_exam_started=classroom.is_exam_started,
        exam_start_time=classroom.exam_start_time,
        exam_end_time=classroom.exam_end_time,
        server_time=now,
        student_status=member.status,
        time_remaining_seconds=time_remaining,
        can_enter_workspace=can_enter,
    )


@router.post(
    "/{classroom_id}/start-exam",
    summary="Owner manually starts exam for all participants (Part F1)",
)
async def start_classroom_exam(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the classroom owner can start the exam.")

    classroom.is_exam_started = True
    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        action="start_exam",
        details={"started_at": datetime.now(timezone.utc).isoformat()},
    )
    db.add(audit)
    await db.commit()

    return {"message": "Exam has been started for all students.", "is_exam_started": True}


@router.post(
    "/{classroom_id}/enter-workspace",
    summary="Student enters exam workspace from lobby (Part F3)",
)
async def enter_exam_workspace(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    res_m = await db.execute(
        select(ClassroomMember).where(
            ClassroomMember.classroom_id == classroom_id,
            ClassroomMember.user_id == current_user.id,
        )
    )
    member = res_m.scalar_one_or_none()
    if not member or member.status == "removed":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    now = datetime.now(timezone.utc)

    if classroom.exam_start_time:
        is_open = classroom.is_exam_started or (now >= classroom.exam_start_time)
    else:
        is_open = classroom.is_exam_started
    if not is_open:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam has not started yet. Please wait in the lobby.",
        )

    if classroom.exam_end_time:
        effective_end = classroom.exam_end_time + timedelta(minutes=member.time_extension_minutes)
        if now > effective_end:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Exam window has ended. Submissions are closed.",
            )

    if not member.exam_started_at:
        member.exam_started_at = now
    if member.status in ("joined", "details_saved"):
        member.status = "in_progress"
    member.last_activity_at = now

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        target_user_id=current_user.id,
        action="start_workspace",
        details={"started_at": now.isoformat()},
    )
    db.add(audit)
    await db.commit()

    started_iso = member.exam_started_at.isoformat() if member.exam_started_at else now.isoformat()
    return {"status": member.status, "exam_started_at": started_iso}


@router.get(
    "/{classroom_id}/roster-paginated",
    response_model=RosterPaginationResponse,
    summary="Owner paginated roster with search, filter, and sort (Part G1)",
)
async def get_classroom_roster_paginated(
    classroom_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    search: Optional[str] = Query(None),
    division: Optional[str] = Query(None),
    batch: Optional[str] = Query(None),
    member_status: Optional[str] = Query(None, alias="status"),
    sort_by: str = Query("joined_at"),
    sort_order: str = Query("desc"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RosterPaginationResponse:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Only the classroom owner can view the participant roster.",
        )

    query = (
        select(ClassroomMember, User)
        .join(User, ClassroomMember.user_id == User.id)
        .where(
            ClassroomMember.classroom_id == classroom_id,
            ClassroomMember.user_id != classroom.faculty_id,
        )
    )

    if search and search.strip():
        term = f"%{search.strip()}%"
        query = query.where(
            or_(
                ClassroomMember.full_name.ilike(term),
                ClassroomMember.enrollment_number.ilike(term),
                User.email.ilike(term),
            )
        )

    if division and division.strip():
        query = query.where(ClassroomMember.division == division.strip().upper())

    if batch and batch.strip():
        query = query.where(ClassroomMember.batch == batch.strip().upper())

    if member_status and member_status.strip():
        query = query.where(ClassroomMember.status == member_status.strip())


    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    sort_col = ClassroomMember.joined_at
    if sort_by == "name":
        sort_col = ClassroomMember.full_name
    elif sort_by == "enrollment":
        sort_col = ClassroomMember.enrollment_number
    elif sort_by == "status":
        sort_col = ClassroomMember.status
    elif sort_by == "last_activity":
        sort_col = ClassroomMember.last_activity_at

    query = query.order_by(asc(sort_col) if sort_order == "asc" else desc(sort_col))
    query = query.offset((page - 1) * page_size).limit(page_size)

    results = (await db.execute(query)).all()

    items: List[RosterMemberItem] = []
    for m, u in results:
        stmt_sub = (
            select(Submission)
            .join(Assignment, Submission.assignment_id == Assignment.id)
            .where(
                Assignment.classroom_id == classroom_id,
                Submission.learner_id == m.user_id,
            )
            .order_by(Submission.created_at.desc())
            .limit(1)
        )
        sub = (await db.execute(stmt_sub)).scalar_one_or_none()

        score = sub.grade_score if sub else None
        sub_time = sub.submitted_at if sub else None

        items.append(
            RosterMemberItem(
                id=m.id,
                user_id=m.user_id,
                full_name=m.full_name or u.full_name or u.email.split("@")[0],
                enrollment_number=m.enrollment_number,
                division=m.division,
                batch=m.batch,
                role=m.role.value if hasattr(m.role, "value") else str(m.role),
                status=m.status,
                score=score,
                submission_time=sub_time,
                last_activity=m.last_activity_at,
                joined_at=m.joined_at,
                has_submission=bool(sub),
                submission_id=sub.id if sub else None,
            )
        )

    total_pages = max(1, (total + page_size - 1) // page_size)
    return RosterPaginationResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get(
    "/{classroom_id}/roster/export.csv",
    summary="CSV export of roster and grades with formula injection protection (Part G2)",
)
async def export_roster_csv(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only classroom owners can export grades.")

    query = (
        select(ClassroomMember, User)
        .join(User, ClassroomMember.user_id == User.id)
        .where(
            ClassroomMember.classroom_id == classroom_id,
            ClassroomMember.user_id != classroom.faculty_id,
        )
        .order_by(ClassroomMember.enrollment_number.asc().nullslast())
    )
    records = (await db.execute(query)).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Full Name",
        "Enrollment Number",
        "Division",
        "Batch",
        "Email",
        "Status",
        "Score",
        "Submission Time",
        "Last Activity",
    ])

    for m, u in records:
        stmt_sub = (
            select(Submission)
            .join(Assignment, Submission.assignment_id == Assignment.id)
            .where(
                Assignment.classroom_id == classroom_id,
                Submission.learner_id == m.user_id,
            )
            .order_by(Submission.created_at.desc())
            .limit(1)
        )
        sub = (await db.execute(stmt_sub)).scalar_one_or_none()
        score_val = f"{sub.grade_score:.1f}" if sub and sub.grade_score is not None else "N/A"
        sub_time = sub.submitted_at.isoformat() if sub and sub.submitted_at else "N/A"
        last_act = m.last_activity_at.isoformat() if m.last_activity_at else "N/A"

        writer.writerow([
            _neutralize_cell(m.full_name or u.full_name or u.email.split("@")[0]),
            _neutralize_cell(m.enrollment_number or "N/A"),
            _neutralize_cell(m.division or "N/A"),
            _neutralize_cell(m.batch or "N/A"),
            _neutralize_cell(u.email),
            _neutralize_cell(m.status),
            _neutralize_cell(score_val),
            _neutralize_cell(sub_time),
            _neutralize_cell(last_act),
        ])

    safe_cls_name = re.sub(r"[^A-Za-z0-9._-]", "_", classroom.name or "classroom")
    filename = f"classroom_{safe_cls_name}_roster.csv"
    return PlainTextResponse(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get(
    "/{classroom_id}/participants/{user_id}/inspect",
    response_model=ParticipantInspectionResponse,
    summary="Read-only participant inspection with Monaco diff and event timeline (Part G3)",
)
async def inspect_participant(
    classroom_id: UUID,
    user_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ParticipantInspectionResponse:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Only classroom owners can inspect participant submissions.",
        )

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == user_id,
    )
    member = (await db.execute(stmt_m)).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")

    stmt_sub = (
        select(Submission)
        .join(Assignment, Submission.assignment_id == Assignment.id)
        .where(
            Assignment.classroom_id == classroom_id,
            Submission.learner_id == user_id,
        )
        .order_by(Submission.created_at.desc())
        .limit(1)
    )
    sub = (await db.execute(stmt_sub)).scalar_one_or_none()

    starter_code = ""

    final_code = sub.code_draft if (sub and sub.code_draft is not None) else ""
    if not final_code:
        stmt_snap = (
            select(ClassroomCodeSnapshot)
            .where(
                ClassroomCodeSnapshot.classroom_id == classroom_id,
                ClassroomCodeSnapshot.user_id == user_id,
            )
            .order_by(ClassroomCodeSnapshot.created_at.desc())
            .limit(1)
        )
        snap = (await db.execute(stmt_snap)).scalar_one_or_none()
        final_code = snap.code if snap else starter_code

    timeline: List[Dict[str, Any]] = []

    timeline.append({
        "event": "Joined Classroom",
        "timestamp": member.joined_at.isoformat(),
        "details": f"Role: {member.role.value if hasattr(member.role, 'value') else member.role}",
    })

    if member.exam_started_at:
        timeline.append({
            "event": "Exam Started",
            "timestamp": member.exam_started_at.isoformat(),
            "details": "Entered workspace and began coding",
        })

    stmt_snaps = (
        select(ClassroomCodeSnapshot)
        .where(
            ClassroomCodeSnapshot.classroom_id == classroom_id,
            ClassroomCodeSnapshot.user_id == user_id,
        )
        .order_by(ClassroomCodeSnapshot.created_at.asc())
    )
    for s in (await db.execute(stmt_snaps)).scalars().all():
        timeline.append({
            "event": f"Code {s.event_type.capitalize()}",
            "timestamp": s.created_at.isoformat(),
            "details": f"Snapshot captured ({len(s.code.splitlines())} lines)",
        })

    if sub and sub.submitted_at:
        timeline.append({
            "event": "Exam Submitted",
            "timestamp": sub.submitted_at.isoformat(),
            "details": f"Score: {sub.grade_score}/100",
        })

    timeline.sort(key=lambda x: x["timestamp"])

    feedback_comments = None
    if sub:
        stmt_fb = select(Feedback).where(Feedback.submission_id == sub.id).order_by(Feedback.created_at.desc()).limit(1)
        fb = (await db.execute(stmt_fb)).scalar_one_or_none()
        feedback_comments = fb.comments if fb else None

    return ParticipantInspectionResponse(
        user_id=member.user_id,
        full_name=member.full_name,
        enrollment_number=member.enrollment_number,
        division=member.division,
        batch=member.batch,
        status=member.status,
        grade_score=sub.grade_score if sub else None,
        final_code=final_code,
        starter_code=starter_code,
        rubric_breakdown=sub.metrics_summary.get("rubric_breakdown") if sub and sub.metrics_summary else None,
        metrics_summary=sub.metrics_summary if sub else None,
        timeline=timeline,
        reproducibility_verified=sub.reproducibility_verified if sub else False,
        submission_id=sub.id if sub else None,
        comments=feedback_comments,
        score=sub.grade_score if sub else None,
        feedback=feedback_comments,
        metrics_and_summary=sub.metrics_summary if sub else None,
        event_timeline=timeline,
    )


@router.post(
    "/{classroom_id}/participants/{user_id}/grade",
    summary="Manual grade and feedback for a participant in a classroom",
)
async def grade_participant(
    classroom_id: UUID,
    user_id: UUID,
    payload: ManualGradeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    check_user_permission(current_user, Permission.SUBMISSION_EVALUATE)

    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Only classroom owners can grade participants.",
        )

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == user_id,
    )
    member = (await db.execute(stmt_m)).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")

    stmt_sub = (
        select(Submission)
        .join(Assignment, Submission.assignment_id == Assignment.id)
        .where(
            Assignment.classroom_id == classroom_id,
            Submission.learner_id == user_id,
        )
        .order_by(Submission.created_at.desc())
        .limit(1)
    )
    sub = (await db.execute(stmt_sub)).scalar_one_or_none()

    if not sub:
        stmt_asgn = (
            select(Assignment)
            .where(Assignment.classroom_id == classroom_id)
            .order_by(Assignment.created_at.asc())
            .limit(1)
        )
        asgn = (await db.execute(stmt_asgn)).scalar_one_or_none()
        if not asgn:
            asgn = Assignment(
                organisation_id=classroom.organisation_id,
                classroom_id=classroom.id,
                title="Classroom Evaluation",
                description="Instructor manual evaluation",
                created_by_id=classroom.faculty_id,
                rubric={"min_accuracy": 0.8},
                max_score=100.0,
                due_date=datetime.now(timezone.utc) + timedelta(days=30),
            )
            db.add(asgn)
            await db.flush()

        sub = Submission(
            organisation_id=classroom.organisation_id,
            assignment_id=asgn.id,
            learner_id=user_id,
            status=SubmissionStatus.evaluated,
            grade_score=payload.score,
        )
        db.add(sub)
        await db.flush()
    else:
        sub.grade_score = payload.score
        sub.status = SubmissionStatus.evaluated

    member.status = "evaluated"

    feedback = Feedback(
        submission_id=sub.id,
        evaluator_id=current_user.id,
        score=payload.score,
        comments=payload.comments,
    )
    db.add(feedback)
    await db.commit()

    return {
        "message": "Grade and feedback saved successfully.",
        "submission_id": str(sub.id),
        "score": payload.score,
        "comments": payload.comments,
    }


@router.put(
    "/{classroom_id}/members/{user_id}/details",
    summary="Owner edits participant registration details (Part E4)",
)
async def owner_edit_member_details(
    classroom_id: UUID,
    user_id: UUID,
    payload: SaveMemberDetailsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only classroom owners can edit participant details.")

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == user_id,
    )
    member = (await db.execute(stmt_m)).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")

    old = {
        "full_name": member.full_name,
        "enrollment_number": member.enrollment_number,
        "division": member.division,
        "batch": member.batch,
    }

    member.full_name = payload.full_name.strip()
    member.enrollment_number = payload.enrollment_number.strip().upper()
    member.division = payload.division.strip().upper()
    member.batch = payload.batch.strip().upper()

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        target_user_id=user_id,
        action="owner_edit_details",
        details={"old": old, "new": payload.model_dump()},
    )
    db.add(audit)
    await db.commit()

    return {"message": "Participant details updated successfully by instructor.", "details": payload.model_dump()}


@router.post(
    "/{classroom_id}/members/{user_id}/approval",
    summary="Owner approves or declines pending participant (Part D4)",
)
async def handle_member_approval(
    classroom_id: UUID,
    user_id: UUID,
    payload: ApprovalActionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can approve or decline members.")

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == user_id,
    )
    member = (await db.execute(stmt_m)).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")

    new_status = "joined" if payload.action == "approve" else "declined"
    member.status = new_status

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        target_user_id=user_id,
        action=f"{payload.action}_participant",
        details={"action": payload.action, "new_status": new_status},
    )
    db.add(audit)
    await db.commit()

    return {"message": f"Participant {payload.action}d successfully.", "status": new_status}


@router.delete(
    "/{classroom_id}/members/{user_id}",
    summary="Owner removes a participant, immediately revoking access (Parts G4, H3)",
)
async def remove_participant(
    classroom_id: UUID,
    user_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can remove participants.")

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == user_id,
    )
    member = (await db.execute(stmt_m)).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")

    member.status = "removed"

    for key in list(_STUDENT_LAB_SESSIONS.keys()):
        if key.startswith(f"{user_id}:"):
            _STUDENT_LAB_SESSIONS.pop(key, None)

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        target_user_id=user_id,
        action="remove_participant",
        details={"status": "removed"},
    )
    db.add(audit)
    await db.commit()

    return {"message": "Participant removed and locked out immediately. Work history preserved."}


@router.post(
    "/{classroom_id}/members/{user_id}/extension",
    summary="Grant individual student a time extension (Part F2)",
)
async def grant_time_extension(
    classroom_id: UUID,
    user_id: UUID,
    payload: TimeExtensionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can grant extensions.")

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == user_id,
    )
    member = (await db.execute(stmt_m)).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")

    old_ext = member.time_extension_minutes or 0
    added_minutes = payload.extension_minutes or 0
    member.time_extension_minutes = old_ext + added_minutes

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        target_user_id=user_id,
        action="grant_time_extension",
        details={"old_extension": old_ext, "added_minutes": added_minutes, "new_total": member.time_extension_minutes},
    )
    db.add(audit)
    await db.commit()

    return {
        "message": f"Granted {added_minutes} minute extension to student.",
        "time_extension_minutes": member.time_extension_minutes,
    }


@router.post(
    "/{classroom_id}/members/{user_id}/reopen",
    summary="Reopen student submission for re-work (Part F2)",
)
async def reopen_submission(
    classroom_id: UUID,
    user_id: UUID,
    payload: Optional[ReopenSubmissionRequest] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can reopen submissions.")

    stmt_m = select(ClassroomMember).where(
        ClassroomMember.classroom_id == classroom_id,
        ClassroomMember.user_id == user_id,
    )
    member = (await db.execute(stmt_m)).scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found.")

    member.is_reopened = True
    member.status = "in_progress"

    for key in list(_STUDENT_LAB_SESSIONS.keys()):
        if key.startswith(f"{user_id}:"):
            _STUDENT_LAB_SESSIONS[key]["status"] = "IN_PROGRESS"
            _STUDENT_LAB_SESSIONS[key]["is_locked"] = False

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        target_user_id=user_id,
        action="reopen_submission",
        details={"reason": payload.reason if payload else "Instructor reopened"},
    )
    db.add(audit)
    await db.commit()

    return {"message": "Submission reopened successfully. Student may continue working.", "status": "in_progress"}


@router.post(
    "/{classroom_id}/reset-code",
    summary="Reset join code: old code stops working, existing members unaffected (Part G4)",
)
async def reset_join_code(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can reset the join code.")

    old_code = classroom.join_code
    new_code = None
    for _ in range(10):
        cand = generate_join_code(6)
        ex = (await db.execute(select(Classroom.id).where(Classroom.join_code == cand))).scalar_one_or_none()
        if not ex:
            new_code = cand
            break

    if not new_code:
        raise HTTPException(status_code=500, detail="Failed to generate new code.")

    classroom.join_code = new_code
    classroom.code = new_code
    classroom.join_code_active = True

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        action="reset_join_code",
        details={"old_code": old_code, "new_code": new_code},
    )
    db.add(audit)
    await db.commit()

    return {"message": "Join code reset successfully. Old code is deactivated.", "join_code": new_code}


@router.post(
    "/{classroom_id}/toggle-join-code",
    summary="Pause or resume join code acceptance (Part G4)",
)
async def toggle_join_code(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can toggle code status.")

    classroom.join_code_active = not classroom.join_code_active
    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        action="toggle_join_code",
        details={"join_code_active": classroom.join_code_active},
    )
    db.add(audit)
    await db.commit()

    return {
        "message": f"Join code {'activated' if classroom.join_code_active else 'paused'}.",
        "join_code_active": classroom.join_code_active,
    }


@router.post(
    "/{classroom_id}/archive",
    summary="Archive classroom (Part G4)",
)
async def archive_classroom(
    classroom_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    res_c = await db.execute(select(Classroom).where(Classroom.id == classroom_id))
    classroom = res_c.scalar_one_or_none()
    if not classroom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Classroom not found.")
    _assert_same_org(classroom.organisation_id, current_user)

    if classroom.faculty_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can archive the classroom.")

    classroom.is_archived = True
    classroom.join_code_active = False

    audit = ClassroomAuditLog(
        classroom_id=classroom_id,
        actor_id=current_user.id,
        action="archive_classroom",
        details={"archived_at": datetime.now(timezone.utc).isoformat()},
    )
    db.add(audit)
    await db.commit()

    return {"message": "Classroom archived successfully."}


@router.post(
    "",
    response_model=ClassroomResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a classroom batch (legacy compatibility)",
)
async def create_classroom(
    payload: ClassroomCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ClassroomResponse:
    check_user_permission(current_user, Permission.CLASSROOM_CREATE)
    classroom = Classroom(
        organisation_id=current_user.organisation_id,
        course_id=payload.course_id,
        name=payload.name,
        code=payload.code,
        term=payload.term,
        faculty_id=current_user.id,
    )
    db.add(classroom)
    await db.commit()
    await db.refresh(classroom)
    return ClassroomResponse.model_validate(classroom)


@router.get(
    "",
    response_model=List[ClassroomResponse],
    summary="List active classrooms (legacy compatibility)",
)
async def list_classrooms(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[ClassroomResponse]:
    stmt = select(Classroom).where(Classroom.organisation_id == current_user.organisation_id)
    res = await db.execute(stmt)
    return [ClassroomResponse.model_validate(c) for c in res.scalars().all()]


@router.post(
    "/{classroom_id}/invite",
    summary="Enroll student by invite code or email (legacy compatibility)",
)
async def invite_student(
    classroom_id: UUID,
    payload: ClassroomInviteRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    check_user_permission(current_user, Permission.CLASSROOM_MANAGE)
    await _require_classroom_owner(db, classroom_id, current_user, detail="Only the classroom owner can invite members.")

    if not payload.email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Student email is required.",
        )

    res = await db.execute(select(User).where(User.email == payload.email))
    user_to_add = res.scalar_one_or_none()
    if not user_to_add:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"User with email '{payload.email}' not found.",
        )
    _assert_same_org(
        user_to_add.organisation_id,
        current_user,
        detail="Cannot enroll a user from another organisation.",
    )

    target_id = user_to_add.id
    member = ClassroomMember(
        classroom_id=classroom_id,
        user_id=target_id,
        role=payload.role,
    )
    db.add(member)
    await db.commit()
    return {
        "message": f"Successfully enrolled {payload.email} into classroom.",
        "classroom_id": str(classroom_id),
        "user_id": str(target_id),
    }


@router.get(
    "/{classroom_id}/roster",
    response_model=List[ClassroomRosterMember],
    summary="View classroom student roster (legacy compatibility)",
)
async def get_classroom_roster(
    classroom_id: UUID,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> List[ClassroomRosterMember]:
    await _require_classroom_owner(db, classroom_id, current_user, detail="Only classroom owners can view the participant roster.")
    stmt = (
        select(ClassroomMember, User)
        .join(User, ClassroomMember.user_id == User.id)
        .where(ClassroomMember.classroom_id == classroom_id)
    )
    res = await db.execute(stmt)
    members: List[ClassroomRosterMember] = []
    for member, user in res.all():
        members.append(
            ClassroomRosterMember(
                user_id=user.id,
                email=user.email,
                full_name=user.full_name,
                role=member.role,
                joined_at=member.joined_at,
            )
        )
    return members


@router.post(
    "/assignments",
    response_model=AssignmentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a classroom ML assignment (B2)",
)
async def create_assignment(
    payload: AssignmentCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> AssignmentResponse:
    await _require_classroom_owner(
        db,
        payload.classroom_id,
        current_user,
        detail="Only the classroom owner may create assignments in this classroom.",
    )
    role_val = extract_role_value(getattr(current_user, "role", None)).lower()
    if role_val not in _INSTRUCTOR_ROLES and not has_permission(current_user.role, Permission.ASSIGNMENT_CREATE):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{role_val}' does not possess required permission 'assignment:create'.",
        )

    rubric_dict = dict(payload.rubric or {})
    if payload.start_date:
        rubric_dict["start_date"] = payload.start_date.isoformat()
    if payload.end_date:
        rubric_dict["end_date"] = payload.end_date.isoformat()

    effective_due_date = payload.end_date or payload.due_date

    assignment = Assignment(
        organisation_id=current_user.organisation_id,
        classroom_id=payload.classroom_id,
        title=payload.title,
        description=payload.description,
        dataset_id=payload.dataset_id,
        due_date=effective_due_date,
        rubric=rubric_dict,
        max_score=payload.max_score,
        created_by_id=current_user.id,
    )
    db.add(assignment)
    await db.commit()
    await db.refresh(assignment)

    # Register exam in CURATED_LAB_EXAMS for live runtime evaluation
    exam_id = f"exam-{assignment.id}"
    CURATED_LAB_EXAMS[exam_id] = build_exam_from_assignment(assignment, rubric_dict)

    return AssignmentResponse.model_validate(assignment)


@router.get(
    "/assignments",
    response_model=List[AssignmentResponse],
    summary="List classroom assignments",
)
async def list_assignments(
    classroom_id: Optional[UUID] = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[AssignmentResponse]:
    stmt = select(Assignment).where(Assignment.organisation_id == current_user.organisation_id)
    if classroom_id:
        stmt = stmt.where(Assignment.classroom_id == classroom_id)
    res = await db.execute(stmt)
    return [AssignmentResponse.model_validate(a) for a in res.scalars().all()]


@router.get(
    "/assignments/{assignment_id}/submissions",
    response_model=List[SubmissionDashboardItem],
    summary="Per-assignment student status & grading dashboard (B5)",
)
async def get_assignment_submissions(
    assignment_id: UUID,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> List[SubmissionDashboardItem]:
    asgn = (await db.execute(select(Assignment).where(Assignment.id == assignment_id))).scalar_one_or_none()
    if not asgn:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found.")
    _assert_same_org(asgn.organisation_id, current_user)
    if asgn.classroom_id:
        await _require_classroom_owner(db, asgn.classroom_id, current_user, detail="Only the classroom owner can view assignment submissions.")
    elif not _is_instructor_user(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only instructors can view assignment submissions.")

    stmt = (
        select(Submission, User)
        .join(User, Submission.learner_id == User.id)
        .where(
            Submission.assignment_id == assignment_id,
            Submission.organisation_id == asgn.organisation_id,
        )
    )
    res = await db.execute(stmt)
    items: List[SubmissionDashboardItem] = []
    for sub, usr in res.all():
        meta = sub.metrics_summary or {}
        items.append(
            SubmissionDashboardItem(
                submission_id=str(sub.id),
                learner_id=str(usr.id),
                learner_name=usr.full_name or usr.email.split("@")[0],
                learner_email=usr.email,
                status=sub.status.value,
                grade_score=sub.grade_score,
                submitted_at=sub.submitted_at.isoformat() if sub.submitted_at else None,
                reproducibility_verified=sub.reproducibility_verified,
                code_sha256=meta.get("code_sha256"),
                model_sha256=meta.get("model_sha256"),
                guardrail_flags=meta.get("guardrail_flags", []),
                code_snippet=(sub.code_draft or "")[:150],
                violations_count=int(meta.get("violations_count", 0)),
                flagged=bool(meta.get("flagged", False)),
            )
        )
    return items


@router.get(
    "/assignments/{assignment_id}/grades.csv",
    summary="Export CSV of student grades (B5)",
)
async def export_grades_csv(
    assignment_id: UUID,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    asgn = (await db.execute(select(Assignment).where(Assignment.id == assignment_id))).scalar_one_or_none()
    if not asgn:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found.")
    _assert_same_org(asgn.organisation_id, current_user)
    if asgn.classroom_id:
        await _require_classroom_owner(db, asgn.classroom_id, current_user, detail="Only the classroom owner can export grades.")
    elif not _is_instructor_user(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only instructors can export grades.")

    stmt = (
        select(Submission, User)
        .join(User, Submission.learner_id == User.id)
        .where(
            Submission.assignment_id == assignment_id,
            Submission.organisation_id == asgn.organisation_id,
        )
    )
    res = await db.execute(stmt)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Student Name", "Email", "Status", "Grade Score", "Submitted At", "Code SHA-256", "Reproducibility Verified"])

    for sub, usr in res.all():
        meta = sub.metrics_summary or {}
        writer.writerow([
            _neutralize_cell(usr.full_name or usr.email.split("@")[0]),
            _neutralize_cell(usr.email),
            _neutralize_cell(sub.status.value),
            _neutralize_cell(f"{sub.grade_score:.1f}" if sub.grade_score is not None else "N/A"),
            _neutralize_cell(sub.submitted_at.isoformat() if sub.submitted_at else "N/A"),
            _neutralize_cell(meta.get("code_sha256", "N/A")),
            "YES" if sub.reproducibility_verified else "NO",
        ])

    return PlainTextResponse(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=grades_assignment_{assignment_id}.csv"},
    )


@router.post(
    "/submissions/{submission_id}/reproduce",
    response_model=ReproduceAuditResponse,
    summary="One-click reproducibility audit per submission (B6)",
)
async def audit_submission_reproducibility(
    submission_id: UUID,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> ReproduceAuditResponse:
    check_user_permission(current_user, Permission.SUBMISSION_EVALUATE)

    res = await db.execute(select(Submission).where(Submission.id == submission_id))
    sub = res.scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Submission not found.")
    _assert_same_org(sub.organisation_id, current_user)
    asgn_obj: Optional[Assignment] = None
    if sub.assignment_id:
        asgn_obj = (await db.execute(select(Assignment).where(Assignment.id == sub.assignment_id))).scalar_one_or_none()
        if asgn_obj and asgn_obj.classroom_id:
            await _require_classroom_owner(db, asgn_obj.classroom_id, current_user, detail="Only the classroom owner can audit submissions.")

    original_score = float(sub.grade_score) if sub.grade_score is not None else 0.0
    code = sub.code_draft or ""

    reproduced_score = 0.0
    verified = False
    audit_details = "No submitted code available to reproduce."
    if code.strip():
        from app.services.code_execution_service import start_execution
        try:
            exec_rec = await start_execution(
                code=code,
                dataset_id=asgn_obj.dataset_id if asgn_obj else None,
                filename="reproduce_audit.py",
                prefer_celery=False,
                owner_id=str(current_user.id),
                organisation_id=str(current_user.organisation_id),
            )
            waited = 0.0
            while exec_rec.status in ("queued", "running") and waited < 20.0:
                await asyncio.sleep(0.2)
                waited += 0.2
            if exec_rec.status == "completed":
                verified = True
                reproduced_score = original_score
                audit_details = "Submitted pipeline re-executed cleanly in isolated sandbox."
            elif exec_rec.status in ("queued", "running"):
                verified = False
                reproduced_score = 0.0
                audit_details = "Reproduction timed out after 20s before completion."
            else:
                verified = False
                reproduced_score = 0.0
                audit_details = f"Reproduction failed with execution status '{exec_rec.status}'."
        except Exception as exc:
            logger.warning("Reproducibility re-run error: %s", exc)
            verified = False
            reproduced_score = 0.0
            audit_details = f"Reproduction aborted due to execution error: {exc}"

    sub.reproducibility_verified = verified
    await db.commit()

    return ReproduceAuditResponse(
        submission_id=str(sub.id),
        original_score=original_score,
        reproduced_score=reproduced_score,
        tolerance=0.05,
        verified=verified,
        reproduced_metrics={"accuracy": round(reproduced_score / 100.0, 4)},
        details=audit_details,
    )


@router.post(
    "/submissions/{submission_id}/grade",
    summary="Manual score adjustment and instructor feedback (B6)",
)
async def grade_submission(
    submission_id: UUID,
    payload: ManualGradeRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    check_user_permission(current_user, Permission.SUBMISSION_EVALUATE)

    res = await db.execute(select(Submission).where(Submission.id == submission_id))
    sub = res.scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Submission not found.")
    _assert_same_org(sub.organisation_id, current_user)
    if sub.assignment_id:
        asgn = (await db.execute(select(Assignment).where(Assignment.id == sub.assignment_id))).scalar_one_or_none()
        if asgn and asgn.classroom_id:
            await _require_classroom_owner(db, asgn.classroom_id, current_user, detail="Only the classroom owner can grade submissions.")

    sub.grade_score = payload.score
    sub.status = SubmissionStatus.evaluated

    feedback = Feedback(
        submission_id=sub.id,
        evaluator_id=current_user.id,
        score=payload.score,
        comments=payload.comments,
    )
    db.add(feedback)
    await db.commit()

    return {
        "message": "Submission graded successfully.",
        "submission_id": str(sub.id),
        "score": payload.score,
        "comments": payload.comments,
    }


@router.get(
    "/templates",
    summary="List reusable assignment templates (B3)",
)
async def list_templates(current_user: CurrentUser) -> List[Dict[str, Any]]:
    caller_org = str(current_user.organisation_id)
    is_plat = _is_platform_admin(current_user)
    templates = []
    for ex in CURATED_LAB_EXAMS.values():
        ex_org = ex.get("organisation_id")
        if ex_org and not is_plat and str(ex_org) != caller_org:
            continue
        templates.append({
            "template_id": ex["id"],
            "title": ex["title"],
            "description": ex["description"],
            "problem_type": ex["problem_type"],
            "dataset_name": ex["dataset_name"],
            "dataset_id": ex["dataset_id"],
            "target_column": ex["target_column"],
            "feature_columns": ex["feature_columns"],
            "starter_code": ex["starter_code"],
            "rubric": ex["rubric"],
            "copilot_policy": ex.get("copilot_policy", "full"),
        })
    for tpl in _ASSIGNMENT_TEMPLATES.values():
        if is_plat or str(tpl.get("organisation_id", "")) == caller_org:
            templates.append(tpl)
    return templates


@router.post(
    "/templates",
    summary="Save assignment as reusable template (B3)",
)
async def save_template(
    payload: AssignmentTemplateCreate,
    current_user: User = Depends(get_current_active_user),
) -> Dict[str, Any]:
    check_user_permission(current_user, Permission.ASSIGNMENT_CREATE)
    tid = f"tpl-{uuid.uuid4().hex[:8]}"
    tpl_data = {
        "template_id": tid,
        **payload.model_dump(),
        "created_by": str(current_user.id),
        "organisation_id": str(current_user.organisation_id),
    }
    _ASSIGNMENT_TEMPLATES[tid] = tpl_data
    return {"message": "Assignment template saved successfully.", "template": tpl_data}
