"""Datasets router.

Provides endpoints for uploading, validating, profiling, health scoring, recommendations, and managing datasets.

Authentication & Multi-tenancy
-------------------------------
All endpoints require a valid Bearer token / httpOnly cookie via ``CurrentUser``.
Read and write operations are strictly scoped to ``current_user.organisation_id``.

Core Endpoints:
    POST /upload              — upload + validate + parse + store
    POST /                    — alias for /upload
    GET  /                    — list organization datasets
    GET  /{dataset_id}        — get dataset metadata by ID
    GET  /{dataset_id}/profile
    GET  /{dataset_id}/health
    GET  /{dataset_id}/recommendations
"""

import csv
import hashlib
import io
import logging
import os
import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.config import settings
from typing import Annotated, Any, Optional
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import resolve_safe_path, validate_safe_id
from app.dependencies import CurrentUser, get_db
from app.models.dataset import Dataset, DatasetStatus
from app.rate_limiter import limiter
from app.schemas.dataset import (
    DataGovernanceReport,
    DatasetHealthResponse,
    DatasetListResponse,
    DatasetPreviewResponse,
    DatasetProfileResponse,
    DatasetRecommendationResponse,
    DatasetResponse,
    DatasetUploadResponse,
    DatasetUploadV2Response,
)
from app.schemas.recommendation import (
    LatestBenchmarkSummary,
    RecommendationJobCreateRequest,
    RecommendationJobCreateResponse,
    RecommendationJobResponse,
)
from app.ingestion.storage_backend import StorageError, get_configured_backend
from app.services.duckdb_profiler import duckdb_profiler_service
from app.services.health import health_service
from app.services.ingestion_service import ingestion_service
from app.services.profiler import TabularDataContainer, profiler_service
from app.services.recommendation import recommendation_service
from app.services.recommendation_job_service import recommendation_job_service


def sanitize_filename(filename: str) -> str:
    """Return a safe filename stripped of path traversal characters."""
    base = os.path.basename(filename)
    cleaned = re.sub(r"[^\w\.-]", "_", base)
    return cleaned or "dataset.csv"


router = APIRouter(prefix="/datasets", tags=["Datasets"])

logger = logging.getLogger("apex_ingestion.router")


@router.get("", response_model=DatasetListResponse, summary="List organization datasets (paginated)")
async def list_datasets(
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    skip: int = 0,
    limit: int = 50,
) -> DatasetListResponse:
    """List datasets registered in active organization session, paginated and scoped to current user's organisation_id.

    - **Pagination**: `skip` (offset) and `limit` (page size).
    - **Multi-tenancy**: Strictly filtered by `current_user.organisation_id`.
    """
    skip_val = max(0, skip)
    limit_val = max(1, min(100, limit))
    org_id = current_user.organisation_id

    if db is None:
        return DatasetListResponse(total=0, skip=skip_val, limit=limit_val, datasets=[])

    try:
        # Total count query filtered by organisation_id
        count_stmt = (
            select(func.count())
            .select_from(Dataset)
            .where(Dataset.organisation_id == org_id)
        )
        total_res = await db.execute(count_stmt)
        total_count = total_res.scalar_one_or_none() or 0

        # Paginated items query
        items_stmt = (
            select(Dataset)
            .where(Dataset.organisation_id == org_id)
            .order_by(Dataset.created_at.desc())
            .offset(skip_val)
            .limit(limit_val)
        )
        res = await db.execute(items_stmt)
        dataset_rows = res.scalars().all()

        dataset_responses = [
            DatasetResponse(
                id=ds.id,
                name=ds.name,
                description=ds.description,
                original_filename=ds.original_filename,
                file_size_bytes=ds.file_size_bytes,
                row_count=ds.row_count,
                column_count=ds.column_count,
                status=ds.status.value if hasattr(ds.status, "value") else str(ds.status),
                version=getattr(ds, "version", "v1") or "v1",
                content_hash=getattr(ds, "content_hash", None),
                file_format=getattr(ds, "file_format", "csv") or "csv",
                organisation_id=ds.organisation_id,
                user_id=ds.user_id,
                created_at=ds.created_at,
                updated_at=ds.updated_at,
            )
            for ds in dataset_rows
        ]

        return DatasetListResponse(
            total=total_count,
            skip=skip_val,
            limit=limit_val,
            datasets=dataset_responses,
        )
    except Exception as exc:
        logger.warning("DB query failed in list_datasets: %s", exc)
        return DatasetListResponse(total=0, skip=skip_val, limit=limit_val, datasets=[])


@router.get(
    "/{dataset_id}",
    response_model=DatasetResponse,
    summary="Get dataset metadata by ID",
)
async def get_dataset_by_id(
    dataset_id: str,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> DatasetResponse:
    """Retrieve basic dataset metadata from PostgreSQL table, including status, row/column counts, file size, and created_at.

    - **Security**: Strictly scoped to `current_user.organisation_id`. Returns 404 if dataset is not found or belongs to another organisation.
    - **Error Handling**: 404 Not Found if dataset does not exist.
    """
    try:
        ds_uuid = uuid.UUID(dataset_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with ID '{dataset_id}' not found.",
        ) from None

    if db is not None:
        try:
            stmt = select(Dataset).where(
                Dataset.id == ds_uuid,
                Dataset.organisation_id == current_user.organisation_id,
            )
            res = await db.execute(stmt)
            ds = res.scalar_one_or_none()
            if ds is not None:
                # Verify that underlying file is actually accessible in storage backend
                backend = get_configured_backend()
                org_str = str(current_user.organisation_id)
                if not backend.exists(dataset_id=str(ds.id), filename=ds.name, organisation_id=org_str):
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"No dataset file found for dataset_id='{dataset_id}'. Physical file is missing from storage.",
                    )

                return DatasetResponse(
                    id=ds.id,
                    name=ds.name,
                    description=ds.description,
                    original_filename=ds.original_filename,
                    file_size_bytes=ds.file_size_bytes,
                    row_count=ds.row_count,
                    column_count=ds.column_count,
                    status=ds.status.value if hasattr(ds.status, "value") else str(ds.status),
                    version=getattr(ds, "version", "v1") or "v1",
                    content_hash=getattr(ds, "content_hash", None),
                    file_format=getattr(ds, "file_format", "csv") or "csv",
                    organisation_id=ds.organisation_id,
                    user_id=ds.user_id,
                    created_at=ds.created_at,
                    updated_at=ds.updated_at,
                )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Database query error in get_dataset_by_id: %s", exc)

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Dataset with ID '{dataset_id}' not found.",
    )


@router.post(
    "/upload",
    response_model=DatasetUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload and validate a CSV dataset",
)
@router.post(
    "",
    response_model=DatasetUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload and validate a CSV dataset (alias)",
)
async def upload_dataset(
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file: UploadFile = File(...),
    version: Annotated[Optional[str], Form()] = None,
) -> DatasetUploadResponse:
    """Validate, parse metadata from, and securely store an uploaded CSV, Parquet, or JSONL dataset.

    - **Validation**: CSV/Parquet/JSONL extension, MIME type, max size (50MB), non-empty file, valid structure.
    - **Versioning**: Immutable dataset versions with SHA-256 content hashes (e.g. v1, v2). Auto-increments if not specified.
    - **Isolation**: Stored under organisation-scoped path for multi-tenant isolation.
    - **HTTP Statuses**:
        - 400 Bad Request: Unsupported format, invalid encoding, empty file.
        - 409 Conflict: Attempted mutation/overwrite of an existing immutable dataset version with different content.
        - 413 Payload Too Large: Size > 50MB.
        - 422 Unprocessable Entity: Missing headers or no data rows.
        - 500 Internal Server Error: Storage failure.
    """
    if not file or not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No file was provided in the upload request.",
        )

    # 1. Extension Validation (CSV, Parquet, JSONL)
    filename_lower = file.filename.lower()
    is_parquet = filename_lower.endswith((".parquet", ".pq"))
    is_json = filename_lower.endswith((".json", ".jsonl", ".ndjson"))
    is_csv = filename_lower.endswith((".csv", ".tsv"))

    if not (is_csv or is_parquet or is_json):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file format. Only CSV (.csv), Parquet (.parquet, .pq), and JSON Lines (.jsonl) files are allowed.",
        )

    # 2. MIME Type Validation (if header provided)
    allowed_mimes = {
        "text/csv",
        "text/plain",
        "application/csv",
        "application/x-csv",
        "text/x-csv",
        "application/vnd.ms-excel",
        "application/octet-stream",
        "application/vnd.apache.parquet",
        "application/parquet",
        "application/x-parquet",
        "application/json",
        "application/x-ndjson",
        "text/tab-separated-values",
    }
    if file.content_type and file.content_type.lower() not in allowed_mimes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid MIME type '{file.content_type}'. Only CSV, Parquet, and JSON Lines files are supported.",
        )

    # 3. Read Content & Size Validation
    try:
        content = await file.read()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to read uploaded file: {str(exc)}",
        ) from exc

    size_bytes = len(content)
    if size_bytes == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty (0 bytes).",
        )

    if size_bytes > settings.max_upload_size_bytes:
        max_mb = settings.max_upload_size_bytes // (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File size ({size_bytes} bytes) exceeds maximum limit of {max_mb} MB.",
        )

    content_hash = hashlib.sha256(content).hexdigest()
    if is_parquet:
        file_format = "parquet"
    elif is_json:
        file_format = "jsonl"
    else:
        file_format = "csv"

    # 4. Parse Structure based on format
    if is_parquet:
        try:
            import pyarrow.parquet as pq

            pq_file = pq.ParquetFile(io.BytesIO(content))
            columns = list(pq_file.schema_arrow.names)
            row_count = int(pq_file.metadata.num_rows)
            if row_count == 0 or len(columns) == 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid Parquet structure: File contains no data rows or columns.",
                )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Malformed Parquet: Failed to parse tabular structure ({str(exc)}).",
            ) from exc
    elif is_json:
        decoded_text = ""
        for encoding in ["utf-8-sig", "utf-8", "iso-8859-1"]:
            try:
                decoded_text = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if not decoded_text:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Malformed JSON: Unable to decode file content.",
            )
        import json

        lines = [line.strip() for line in decoded_text.splitlines() if line.strip()]
        if not lines:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid JSON structure: File contains no data rows.",
            )
        try:
            stripped_full = decoded_text.lstrip()
            if stripped_full.startswith("["):
                full_arr = json.loads(decoded_text)
                if isinstance(full_arr, list) and len(full_arr) > 0 and isinstance(full_arr[0], dict):
                    columns = list(full_arr[0].keys())
                    row_count = len(full_arr)
                else:
                    raise ValueError("JSON array elements must be non-empty objects")
            else:
                sample_obj = json.loads(lines[0])
                if isinstance(sample_obj, dict):
                    columns = list(sample_obj.keys())
                    row_count = len(lines)
                else:
                    raise ValueError("JSON records must be objects")
        except Exception as j_exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Malformed JSON: Failed to parse tabular records ({str(j_exc)}).",
            ) from j_exc
    else:
        # Decode Content & Parse CSV Structure
        decoded_text = ""
        for encoding in ["utf-8-sig", "utf-8", "iso-8859-1"]:
            try:
                decoded_text = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue

        if not decoded_text:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Malformed CSV file: Unable to decode file content with UTF-8 or ISO-8859-1.",
            )

        try:
            sample_stream = io.StringIO(decoded_text)
            reader = csv.reader(sample_stream)

            # Read header row
            header = next(reader, None)
            if not header or not any(col.strip() for col in header):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid CSV structure: File is missing a valid header row.",
                )

            if any(not col.strip() for col in header):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid CSV structure: Header row contains blank or unnamed column(s).",
                )
            columns = [col.strip() for col in header]

            # Streaming count of data rows to avoid materialising millions of Python objects in RAM
            row_count = sum(1 for row in reader if row and any(row))

            if row_count == 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid CSV structure: File contains headers but no valid data rows.",
                )

        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Malformed CSV: Failed to parse tabular structure ({str(exc)}).",
            ) from exc

    # 5. Versioning & Immutability Resolution
    safe_filename = sanitize_filename(file.filename)
    target_version = version.strip() if version and version.strip() else None

    if db is not None:
        try:
            stmt = (
                select(Dataset)
                .where(
                    Dataset.organisation_id == current_user.organisation_id,
                    (Dataset.name == safe_filename) | (Dataset.original_filename == file.filename),
                )
                .order_by(Dataset.created_at.desc())
            )
            res = await db.execute(stmt)
            existing_datasets = res.scalars().all()

            if target_version:
                for ex in existing_datasets:
                    if ex.version == target_version:
                        if ex.content_hash == content_hash:
                            # Idempotent re-upload of identical immutable version
                            backend = get_configured_backend()
                            org_id_str = str(current_user.organisation_id)
                            if not backend.exists(dataset_id=str(ex.id), filename=safe_filename, organisation_id=org_id_str):
                                try:
                                    backend.save_stream(
                                        chunks=[content],
                                        dataset_id=str(ex.id),
                                        filename=safe_filename,
                                        organisation_id=org_id_str,
                                    )
                                    logger.info("Restored missing storage file for dataset %s (%s)", ex.id, safe_filename)
                                except Exception as save_err:
                                    logger.error("Failed restoring storage file for dataset %s: %s", ex.id, save_err)
                            return DatasetUploadResponse(
                                dataset_id=ex.id,
                                filename=ex.name,
                                size_bytes=ex.file_size_bytes or size_bytes,
                                uploaded_at=ex.created_at,
                                status="uploaded",
                                version=ex.version,
                                content_hash=ex.content_hash,
                                file_format=ex.file_format,
                                row_count=ex.row_count,
                                column_count=ex.column_count,
                                columns=columns,
                            )
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Dataset '{safe_filename}' version '{target_version}' already exists "
                                f"with content hash '{ex.content_hash}'. Dataset versions are immutable."
                            ),
                        )
            else:
                # Auto-versioning: check if identical content already exists
                for ex in existing_datasets:
                    if ex.content_hash == content_hash:
                        backend = get_configured_backend()
                        org_id_str = str(current_user.organisation_id)
                        if not backend.exists(dataset_id=str(ex.id), filename=safe_filename, organisation_id=org_id_str):
                            try:
                                backend.save_stream(
                                    chunks=[content],
                                    dataset_id=str(ex.id),
                                    filename=safe_filename,
                                    organisation_id=org_id_str,
                                )
                                logger.info("Restored missing storage file for dataset %s (%s)", ex.id, safe_filename)
                            except Exception as save_err:
                                logger.error("Failed restoring storage file for dataset %s: %s", ex.id, save_err)
                        return DatasetUploadResponse(
                            dataset_id=ex.id,
                            filename=ex.name,
                            size_bytes=ex.file_size_bytes or size_bytes,
                            uploaded_at=ex.created_at,
                            status="uploaded",
                            version=ex.version,
                            content_hash=ex.content_hash,
                            file_format=ex.file_format,
                            row_count=ex.row_count,
                            column_count=ex.column_count,
                            columns=columns,
                        )
                if existing_datasets:
                    max_v = 1
                    for ex in existing_datasets:
                        v_str = ex.version or "v1"
                        if v_str.startswith("v") and v_str[1:].isdigit():
                            try:
                                max_v = max(max_v, int(v_str[1:]))
                            except ValueError:
                                pass
                    target_version = f"v{max_v + 1}"
                else:
                    target_version = "v1"
        except HTTPException:
            raise
        except Exception as exc:
            logger.debug("Version resolution error in upload_dataset: %s", exc)
            target_version = target_version or "v1"
    else:
        target_version = target_version or "v1"

    version = target_version

    # 6. Safe Storage — delegated to StorageBackend with Organisation Scoping
    dataset_id = uuid.uuid4()
    org_id_str = str(current_user.organisation_id)
    backend = get_configured_backend()

    logger.info(
        "POST /upload — selected StorageBackend: %s (type=%s, org=%s)",
        type(backend).__name__,
        getattr(backend, "_backend", type(backend).__name__),
        org_id_str,
    )

    try:
        location = backend.save_stream(
            chunks=[content],
            dataset_id=str(dataset_id),
            filename=safe_filename,
            organisation_id=org_id_str,
        )
    except StorageError as exc:
        logger.error(
            "POST /upload — storage FAILED backend=%s file='%s': %s",
            type(backend).__name__,
            safe_filename,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to store uploaded dataset: {exc}",
        ) from exc
    except OSError as exc:
        logger.error(
            "POST /upload — OSError backend=%s file='%s': %s",
            type(backend).__name__,
            safe_filename,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to store uploaded dataset on server: {exc}",
        ) from exc

    logger.info(
        "POST /upload — stored OK backend=%s path='%s' size=%d bytes",
        location.backend,
        location.path,
        location.size_bytes,
    )

    uploaded_at = datetime.now(timezone.utc)

    # 7. Persist Dataset record to PostgreSQL
    if db is not None:
        try:
            db_dataset = Dataset(
                id=dataset_id,
                name=safe_filename,
                description=f"Uploaded {file_format.upper()} {safe_filename} ({version})",
                file_path=location.path,
                file_size_bytes=size_bytes,
                original_filename=file.filename,
                row_count=row_count,
                column_count=len(columns),
                status=DatasetStatus.ready,
                version=version,
                content_hash=content_hash,
                file_format=file_format,
                organisation_id=current_user.organisation_id,
                user_id=current_user.id,
            )
            db.add(db_dataset)
            await db.commit()
        except Exception as exc:
            logger.warning("Failed to persist Dataset to DB (non-fatal for upload): %s", exc)

    return DatasetUploadResponse(
        dataset_id=dataset_id,
        filename=safe_filename,
        size_bytes=size_bytes,
        uploaded_at=uploaded_at,
        status="uploaded",
        version=version,
        content_hash=content_hash,
        file_format=file_format,
        row_count=row_count,
        column_count=len(columns),
        columns=columns,
    )


@router.delete(
    "/{dataset_id}",
    summary="Delete a dataset version (enforces immutable audit lineage guard)",
)
async def delete_dataset(
    dataset_id: str,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Delete a dataset version only if no training jobs depend on its immutable audit lineage.

    - **Audit Lineage**: Returns 409 Conflict if any training jobs reference this dataset version.
    - **Security**: Strictly scoped to current_user.organisation_id.
    """
    try:
        ds_uuid = uuid.UUID(dataset_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with ID '{dataset_id}' not found.",
        ) from None

    stmt = select(Dataset).where(
        Dataset.id == ds_uuid,
        Dataset.organisation_id == current_user.organisation_id,
    )
    res = await db.execute(stmt)
    ds = res.scalar_one_or_none()
    if ds is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with ID '{dataset_id}' not found.",
        )

    # Check immutable audit lineage: verify if jobs reference this dataset
    from app.models.job import Job

    job_stmt = select(func.count()).select_from(Job).where(Job.dataset_id == ds_uuid)
    job_res = await db.execute(job_stmt)
    job_count = job_res.scalar_one_or_none() or 0

    if job_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot delete dataset '{ds.name}' version '{ds.version}': "
                f"{job_count} training job(s) and model artifacts depend on its immutable audit lineage."
            ),
        )

    # Clean up storage file (local or MinIO/S3 backend) if it exists
    try:
        backend = get_configured_backend()
        backend.delete(
            dataset_id=str(ds.id),
            filename=ds.name,
            organisation_id=str(current_user.organisation_id),
        )
    except Exception as backend_err:
        logger.warning("Could not remove dataset '%s' from storage backend: %s", ds.id, backend_err)

    if ds.file_path and os.path.exists(ds.file_path):
        try:
            os.remove(ds.file_path)
        except OSError as os_err:
            logger.warning("Could not remove file '%s' during dataset deletion: %s", ds.file_path, os_err)

    # Delete record from PostgreSQL
    await db.delete(ds)
    await db.commit()

    return {
        "deleted": True,
        "dataset_id": dataset_id,
        "name": ds.name,
        "version": ds.version,
        "content_hash": ds.content_hash,
    }


@router.get(
    "/{dataset_id}/profile",
    response_model=DatasetProfileResponse,
    summary="Get comprehensive statistical and quality profile of a dataset",
)
async def get_dataset_profile(
    dataset_id: str,
    current_user: CurrentUser,
    db: Annotated[Optional[AsyncSession], Depends(get_db)] = None,
) -> DatasetProfileResponse:
    """Analyze and return comprehensive schema, statistics, and quality profile for a dataset."""
    org_id_str = str(current_user.organisation_id)
    validate_safe_id(dataset_id, label="dataset_id")
    org_dir = str(resolve_safe_path(settings.upload_dir, org_id_str))

    matched_filename = None
    matched_file_path = None
    prefix = f"{dataset_id}_"

    # Query DB metadata if available (enforce tenant boundary when record exists)
    ds_version = "v1"
    ds_content_hash = None
    db_record_any_org = False
    if db is not None:
        try:
            ds_uuid = uuid.UUID(dataset_id)
            stmt = select(Dataset).where(Dataset.id == ds_uuid)
            res = await db.execute(stmt)
            ds_any = res.scalar_one_or_none()
            ds_org = getattr(ds_any, "organisation_id", None) if ds_any is not None else None
            if ds_any is not None and isinstance(ds_org, (uuid.UUID, str)):
                db_record_any_org = True
                if str(ds_org) != org_id_str:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Dataset with ID '{dataset_id}' was not found on server.",
                    )
                ds_version = getattr(ds_any, "version", "v1") or "v1"
                ds_content_hash = getattr(ds_any, "content_hash", None)
                if ds_any.file_path and os.path.isfile(ds_any.file_path):
                    matched_file_path = ds_any.file_path
                    matched_filename = ds_any.name or os.path.basename(ds_any.file_path)
        except HTTPException:
            raise
        except Exception as db_exc:
            logger.debug("Could not retrieve dataset DB record for profile metadata: %s", db_exc)

    # 1. Search in organisation-scoped upload directory
    if not matched_file_path and os.path.exists(org_dir):
        for fname in os.listdir(org_dir):
            if fname == dataset_id or fname.startswith(prefix):
                matched_filename = fname[len(prefix) :] if fname.startswith(prefix) else fname
                matched_file_path = os.path.join(org_dir, fname)
                break

    # 2. Search shared pitfalls or top-level unscoped uploads only if no DB record exists
    if not matched_file_path and not db_record_any_org:
        pitfalls_dir = os.path.join(settings.upload_dir, "pitfalls")
        if os.path.isdir(pitfalls_dir):
            for fname in os.listdir(pitfalls_dir):
                fpath = os.path.join(pitfalls_dir, fname)
                if os.path.isfile(fpath) and (fname == dataset_id or fname.startswith(prefix)):
                    matched_filename = fname[len(prefix) :] if fname.startswith(prefix) else fname
                    matched_file_path = fpath
                    break

    # 3. Scoped fallback search in configured StorageBackend / MinIO
    if not matched_file_path or not os.path.isfile(matched_file_path):
        try:
            from services.worker.core.dataset_loader import find_dataset_path

            resolved_path = find_dataset_path(dataset_id, organisation_id=org_id_str)
            if resolved_path and os.path.isfile(resolved_path):
                matched_file_path = resolved_path
                matched_filename = os.path.basename(resolved_path)
        except Exception:
            pass

    if not matched_file_path or not os.path.isfile(matched_file_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with ID '{dataset_id}' was not found on server.",
        )

    # Primary: DuckDB Out-of-Core Profiling (Sub-second streaming, zero host OOM, Leakage Guardrails)
    try:
        return duckdb_profiler_service.profile_file(
            file_path=matched_file_path,
            dataset_id=dataset_id,
            filename=matched_filename or "dataset.csv",
            version=ds_version,
            content_hash=ds_content_hash,
        )
    except Exception as duck_exc:
        logger.warning(
            "DuckDB out-of-core profiling failed for '%s' (%s), falling back to in-memory reader: %s",
            dataset_id,
            matched_file_path,
            duck_exc,
        )

    # Fallback: In-memory legacy CSV profiling
    try:
        size_bytes = os.path.getsize(matched_file_path)
        with open(matched_file_path, "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.DictReader(f)
            columns = reader.fieldnames or []
            rows = [dict(r) for r in reader]

        container = TabularDataContainer(
            dataset_id=dataset_id,
            filename=matched_filename or "dataset.csv",
            columns=columns,
            rows=rows,
            memory_usage_bytes=size_bytes,
        )

        legacy_profile = profiler_service.profile(container)
        return DatasetProfileResponse(
            dataset_id=legacy_profile.dataset_id,
            filename=legacy_profile.filename,
            row_count=legacy_profile.row_count,
            column_count=legacy_profile.column_count,
            file_format="csv",
            engine="streaming-fallback",
            version=ds_version,
            content_hash=ds_content_hash,
            memory_usage_bytes=legacy_profile.memory_usage_bytes,
            duplicate_rows=legacy_profile.duplicate_rows,
            duplicate_columns=legacy_profile.duplicate_columns,
            empty_columns=legacy_profile.empty_columns,
            total_missing_values=legacy_profile.total_missing_values,
            columns=legacy_profile.columns,
            governance=DataGovernanceReport(),
        )

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to profile dataset '{dataset_id}': {str(exc)}",
        ) from exc


@router.get(
    "/{dataset_id}/preview",
    response_model=DatasetPreviewResponse,
    summary="Get preview sample rows from dataset via streaming DuckDB reader",
)
async def get_dataset_preview(
    dataset_id: str,
    current_user: CurrentUser,
    limit: int = 100,
    db: Annotated[Optional[AsyncSession], Depends(get_db)] = None,
) -> DatasetPreviewResponse:
    """Retrieve top N preview rows for a dataset directly from disk via DuckDB zero-copy streaming."""
    org_id_str = str(current_user.organisation_id)
    validate_safe_id(dataset_id, label="dataset_id")
    org_dir = str(resolve_safe_path(settings.upload_dir, org_id_str))
    prefix = f"{dataset_id}_"
    matched_file_path = None
    db_record_any_org = False

    # Enforce DB tenant ownership first when DB record exists
    if db is not None:
        try:
            ds_uuid = uuid.UUID(dataset_id)
            stmt = select(Dataset).where(Dataset.id == ds_uuid)
            res = await db.execute(stmt)
            ds_any = res.scalar_one_or_none()
            ds_org = getattr(ds_any, "organisation_id", None) if ds_any is not None else None
            if ds_any is not None and isinstance(ds_org, (uuid.UUID, str)):
                db_record_any_org = True
                if str(ds_org) != org_id_str:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Dataset with ID '{dataset_id}' was not found on server.",
                    )
                if ds_any.file_path and os.path.isfile(ds_any.file_path):
                    matched_file_path = ds_any.file_path
        except HTTPException:
            raise
        except Exception:
            pass

    # 1. Search in organisation-scoped upload directory
    if not matched_file_path and os.path.exists(org_dir):
        for fname in os.listdir(org_dir):
            if fname == dataset_id or fname.startswith(prefix):
                matched_file_path = os.path.join(org_dir, fname)
                break

    # 2. Search shared pitfalls only when no DB record exists
    if not matched_file_path and not db_record_any_org:
        pitfalls_dir = os.path.join(settings.upload_dir, "pitfalls")
        if os.path.isdir(pitfalls_dir):
            for fname in os.listdir(pitfalls_dir):
                fpath = os.path.join(pitfalls_dir, fname)
                if os.path.isfile(fpath) and (fname == dataset_id or fname.startswith(prefix)):
                    matched_file_path = fpath
                    break

    # 3. Scoped fallback search in worker candidate loader
    if not matched_file_path or not os.path.isfile(matched_file_path):
        try:
            from services.worker.core.dataset_loader import find_dataset_path
            resolved_path = find_dataset_path(dataset_id, organisation_id=org_id_str)
            if resolved_path and os.path.isfile(resolved_path):
                matched_file_path = resolved_path
        except Exception:
            pass

    if not matched_file_path or not os.path.isfile(matched_file_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with ID '{dataset_id}' was not found on server.",
        )

    def _sanitize_records_for_json(records: list[dict[Any, Any]]) -> list[dict[str, Any]]:
        import math
        import numpy as np
        import pandas as pd
        cleaned: list[dict[str, Any]] = []
        for r in records:
            clean_row: dict[str, Any] = {}
            for k, v in r.items():
                key_str = k if isinstance(k, str) else str(k)
                if v is None:
                    clean_row[key_str] = None
                elif isinstance(v, (bool, np.bool_)):
                    clean_row[key_str] = bool(v)
                elif isinstance(v, (float, np.floating)):
                    clean_row[key_str] = None if (math.isnan(v) or math.isinf(v)) else float(v)
                elif isinstance(v, (int, np.integer)):
                    clean_row[key_str] = int(v)
                elif pd.isna(v):
                    clean_row[key_str] = None
                elif hasattr(v, "isoformat"):
                    clean_row[key_str] = v.isoformat()
                else:
                    clean_row[key_str] = str(v)
            cleaned.append(clean_row)
        return cleaned

    safe_limit = max(1, min(1000, limit))

    # Fast path: DuckDB streaming
    con = None
    try:
        import duckdb
        con = duckdb.connect(database=":memory:")
        safe_path = matched_file_path.replace("'", "''")
        path_lower = matched_file_path.lower()
        if path_lower.endswith((".parquet", ".pq")):
            query = f"SELECT * FROM read_parquet('{safe_path}') LIMIT {safe_limit}"
        elif path_lower.endswith((".json", ".jsonl", ".ndjson")):
            query = f"SELECT * FROM read_json_auto('{safe_path}') LIMIT {safe_limit}"
        else:
            query = f"SELECT * FROM read_csv_auto('{safe_path}', header=True) LIMIT {safe_limit}"
        preview_df = con.execute(query).fetchdf()

        columns = [c if isinstance(c, str) else str(c) for c in preview_df.columns]
        rows = _sanitize_records_for_json(preview_df.to_dict(orient="records"))

        return DatasetPreviewResponse(
            dataset_id=dataset_id,
            filename=os.path.basename(matched_file_path),
            columns=columns,
            rows=rows,
            preview_count=len(rows),
        )
    except Exception as duck_err:
        logger.warning("DuckDB preview failed for %s, falling back to pandas: %s", matched_file_path, duck_err)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    # Fallback path: Pandas nrows / head
    try:
        import pandas as pd
        path_lower = matched_file_path.lower()
        if path_lower.endswith((".parquet", ".pq")):
            raw_preview = pd.read_parquet(matched_file_path).head(safe_limit)
        elif path_lower.endswith((".json", ".jsonl", ".ndjson")):
            try:
                raw_preview = pd.read_json(matched_file_path, lines=True, nrows=safe_limit)
            except ValueError:
                raw_preview = pd.read_json(matched_file_path)
            if isinstance(raw_preview, pd.Series):
                raw_preview = raw_preview.to_frame()
            elif not isinstance(raw_preview, pd.DataFrame):
                raise ValueError("Unsupported JSON structure for tabular preview.")
            raw_preview = raw_preview.head(safe_limit)
        else:
            raw_preview = pd.read_csv(matched_file_path, nrows=safe_limit)
        columns = [c if isinstance(c, str) else str(c) for c in raw_preview.columns]
        rows = _sanitize_records_for_json(raw_preview.to_dict(orient="records"))
        return DatasetPreviewResponse(
            dataset_id=dataset_id,
            filename=os.path.basename(matched_file_path),
            columns=columns,
            rows=rows,
            preview_count=len(rows),
        )
    except Exception as read_err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to read preview rows: {str(read_err)}",
        ) from read_err


@router.get(
    "/{dataset_id}/health",
    response_model=DatasetHealthResponse,
    summary="Get enterprise quality health score and audit report for a dataset",
)
async def get_dataset_health(
    dataset_id: str,
    current_user: CurrentUser,
    db: Annotated[Optional[AsyncSession], Depends(get_db)] = None,
) -> DatasetHealthResponse:
    """Evaluate and return dataset health score, grade, warnings, issues, and recommendations.

    Consumes DatasetProfileResponse (single source of truth). Does NOT re-parse raw files.
    """
    profile = await get_dataset_profile(dataset_id, current_user, db=db)
    return health_service.evaluate_health(profile)


@router.get(
    "/{dataset_id}/recommendations",
    response_model=DatasetRecommendationResponse,
    summary="Get ML problem type, model architectures, and preprocessing recommendations",
)
async def get_dataset_recommendations(
    dataset_id: str,
    current_user: CurrentUser,
    db: Annotated[Optional[AsyncSession], Depends(get_db)] = None,
) -> DatasetRecommendationResponse:
    """Produce ML task recommendations, candidate targets, feature actions, and model choices.

    Consumes DatasetProfileResponse and DatasetHealthResponse (sources of truth).
    Optionally attaches latest completed evidence-based benchmark if available.
    """
    profile = await get_dataset_profile(dataset_id, current_user, db=db)
    health = health_service.evaluate_health(profile)
    resp = recommendation_service.generate_recommendations(profile, health)

    if db is not None:
        try:
            latest_bench = await recommendation_job_service.get_latest_completed_job(
                dataset_id=dataset_id,
                organisation_id=current_user.organisation_id,
                db=db,
            )
            if latest_bench:
                rec = latest_bench.recommendation
                resp.latest_benchmark = LatestBenchmarkSummary(
                    job_id=latest_bench.job_id,
                    status=latest_bench.status,
                    algorithm_id=rec.algorithm_id if rec else None,
                    algorithm_name=rec.display_name if rec else None,
                    score=rec.score if rec else None,
                    metric=(latest_bench.reproducibility or {}).get("metric"),
                    completed_at=latest_bench.completed_at,
                )
        except Exception as exc:
            logger.debug("Failed to query latest recommendation benchmark for dataset %s: %s", dataset_id, exc)

    return resp


@router.post(
    "/{dataset_id}/recommendations",
    response_model=RecommendationJobCreateResponse,
    summary="Create or deduplicate an automatic algorithm recommendation benchmark job",
)
@limiter.limit("10/minute")
async def create_dataset_recommendation_job(
    request: Request,
    dataset_id: str,
    body: RecommendationJobCreateRequest,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    """Submit an automatic algorithm recommendation job for this dataset.

    Returns:
    - HTTP 202 Accepted (deduplicated=false) for newly queued jobs.
    - HTTP 202 Accepted (deduplicated=true) when joining an existing active job.
    - HTTP 200 OK (cached=true) when served from a previously completed benchmark cache.
    """
    job_resp, http_status, is_cached, is_dedup = await recommendation_job_service.create_or_deduplicate_job(
        dataset_id=dataset_id,
        request=body,
        current_user=current_user,
        db=db,
    )
    result_obj = RecommendationJobCreateResponse(
        job=job_resp,
        cached=is_cached,
        deduplicated=is_dedup,
    )
    return JSONResponse(
        status_code=http_status,
        content=jsonable_encoder(result_obj),
    )


@router.get(
    "/{dataset_id}/recommendations/{recommendation_job_id}",
    response_model=RecommendationJobResponse,
    summary="Get status and results of a specific recommendation benchmark job",
)
async def get_dataset_recommendation_job(
    dataset_id: str,
    recommendation_job_id: str,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RecommendationJobResponse:
    """Retrieve typed state and benchmark results of a recommendation job."""
    return await recommendation_job_service.get_recommendation_job(
        dataset_id=dataset_id,
        job_id=recommendation_job_id,
        current_user=current_user,
        db=db,
    )


@router.post(
    "/{dataset_id}/recommendations/{recommendation_job_id}/cancel",
    response_model=RecommendationJobResponse,
    summary="Cancel an active recommendation benchmark job",
)
async def cancel_dataset_recommendation_job(
    dataset_id: str,
    recommendation_job_id: str,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RecommendationJobResponse:
    """Cancel an active recommendation job cooperatively."""
    return await recommendation_job_service.cancel_recommendation_job(
        dataset_id=dataset_id,
        job_id=recommendation_job_id,
        current_user=current_user,
        db=db,
    )


# ---------------------------------------------------------------------------
# Version 2 — Streaming ingestion endpoint
# ---------------------------------------------------------------------------


@router.post(
    "/upload/v2",
    response_model=DatasetUploadV2Response,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Stream-upload a CSV dataset via the v2 ingestion pipeline",
    description=(
        "Upload a CSV file using the Version 2 enterprise ingestion pipeline. "
        "The endpoint performs a fast pre-screen (extension, MIME, header row) "
        "and streams the file to storage in 64 KB chunks — the full file content "
        "is never loaded into memory simultaneously. "
        "Returns HTTP 202 Accepted immediately. "
        "The background pipeline (Celery or daemon thread fallback) runs CSV "
        "validation, schema fingerprinting, and statistical profiling. "
        "Poll the returned ``poll_url`` for live progress via the existing "
        "``GET /api/v1/jobs/{job_id}/progress`` endpoint."
    ),
    response_description=(
        "202 Accepted — ingestion job queued. "
        "Poll poll_url for status; dataset_id is available for profile/health "
        "endpoints once the job reaches COMPLETED status."
    ),
)
async def upload_dataset_v2(
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file: UploadFile = File(
        ...,
        description="CSV file to ingest (max 200 MB, UTF-8 or ISO-8859-1 encoded).",
    ),
) -> DatasetUploadV2Response:
    """Stream-ingest a CSV file and queue a background validation + profiling job.

    Unlike the v1 ``/upload`` endpoint which blocks until parsing completes,
    this endpoint returns immediately after the file is safely on disk.
    The background job performs:

    1. Full streaming CSV validation (encoding, delimiter, header, row count).
    2. Deterministic schema fingerprint generation from column metadata.
    3. Statistical column profiling via the shared ``profiler_service``.

    **HTTP Statuses**:
    - ``202 Accepted``: File stored; ingestion pipeline queued.
    - ``400 Bad Request``: Invalid extension, MIME type, or encoding.
    - ``413 Payload Too Large``: File exceeds the 200 MB limit.
    - ``422 Unprocessable Entity``: Missing or blank CSV header row.
    - ``500 Internal Server Error``: Disk write failure.
    """
    return await ingestion_service.create_ingestion_job(
        file,
        user_id=str(current_user.id),
        organisation_id=str(current_user.organisation_id),
        db=db,
    )
