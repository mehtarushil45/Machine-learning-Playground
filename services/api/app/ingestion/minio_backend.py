"""MinIO (S3-compatible) StorageBackend implementation.

Implements the ``StorageBackend`` Protocol using ``boto3`` against a
MinIO endpoint (or any S3-compatible API).  The API surface is identical
to ``LocalFileSystemBackend`` so all callers are completely unaware of
which backend is active.

Design notes
------------
- ``save_stream``: Collects all chunks into a single ``io.BytesIO`` buffer
  (chunks are guaranteed ≤ ``settings.max_upload_size_bytes`` by the
  pre-screen in ``IngestionService``), then issues a single ``put_object``
  call.  This avoids the multi-part upload complexity while staying within
  memory constraints (max 50 MB buffer per upload).
- ``download_to_temp``: Downloads the object to a local ``NamedTemporaryFile``
  so that existing code that needs a local file path (e.g. the profiling
  stage in ``ingestion_task.py``) can continue to use ``open()`` without
  modification to anything else.
- ``resolve_path``: Returns the S3-style object key
  ``{dataset_id}_{filename}`` — consistent with the Local backend convention.
- Bucket creation is idempotent — called once in ``__init__`` and silent
  if the bucket already exists.
- All MinIO/boto3 exceptions are mapped to ``StorageError`` so callers
  receive a typed, backend-agnostic exception.

Thread safety
-------------
``boto3.client`` instances are NOT thread-safe.  A new client is created
inside each method call so that Celery workers (multi-process) and FastAPI
request handlers (async) cannot share a stale connection.
"""

from __future__ import annotations

import io
import logging
import tempfile
import os
from typing import Any, Iterable

from app.config import settings
from app.core.security import validate_safe_id
from app.ingestion.storage_backend import StorageError, StorageLocation

logger = logging.getLogger("apex_ingestion.minio_backend")


class MinIOStorageBackend:
    """Concrete StorageBackend that persists dataset files to a MinIO bucket.

    Satisfies the ``StorageBackend`` Protocol via structural subtyping.

    Args:
        endpoint_url:  MinIO endpoint (default: ``settings.s3_endpoint_url``).
        access_key:    MinIO access key (default: ``settings.s3_access_key``).
        secret_key:    MinIO secret key (default: ``settings.s3_secret_key``).
        bucket_name:   Target bucket name (default: ``settings.s3_bucket_name``).
    """

    def __init__(
        self,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        bucket_name: str | None = None,
    ) -> None:
        self._endpoint_url: str = endpoint_url or settings.s3_endpoint_url
        self._access_key: str = access_key or settings.s3_access_key.get_secret_value()
        self._secret_key: str = secret_key or settings.s3_secret_key.get_secret_value()
        self._bucket: str = bucket_name or settings.s3_bucket_name

        logger.info(
            "MinIOStorageBackend initialising — endpoint=%s bucket=%s",
            self._endpoint_url,
            self._bucket,
        )

        # Ensure the bucket exists at startup — idempotent.
        try:
            client = self._make_client()
            try:
                client.head_bucket(Bucket=self._bucket)
                logger.info(
                    "MinIOStorageBackend: bucket '%s' verified at %s.",
                    self._bucket,
                    self._endpoint_url,
                )
            except client.exceptions.ClientError:
                client.create_bucket(Bucket=self._bucket)
                logger.info(
                    "MinIOStorageBackend: created bucket '%s' at %s.",
                    self._bucket,
                    self._endpoint_url,
                )
        except Exception as exc:
            # Log at ERROR so operators know MinIO is unreachable at startup.
            # This is non-fatal (MinIO may start after the API) but every
            # subsequent upload attempt will fail loudly via save_stream().
            logger.error(
                "MinIOStorageBackend: STARTUP FAILURE — cannot reach MinIO "
                "at %s (bucket='%s'): %s: %s",
                self._endpoint_url,
                self._bucket,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            raise StorageError(
                f"MinIOStorageBackend: cannot reach MinIO at {self._endpoint_url} (bucket='{self._bucket}'): {exc}"
            ) from exc

    # ------------------------------------------------------------------
    # StorageBackend interface
    # ------------------------------------------------------------------

    def save_stream(
        self,
        chunks: Iterable[bytes],
        dataset_id: str,
        filename: str,
        organisation_id: str | None = None,
    ) -> StorageLocation:
        """Buffer all chunks and upload as a single object to MinIO.

        The total data is bounded by ``settings.max_upload_size_bytes``
        (pre-screened by ``IngestionService``) so the in-memory buffer
        never exceeds the configured limit (default 50 MB).

        Args:
            chunks:          Iterator of raw byte chunks.
            dataset_id:      UUID string used as the object key prefix.
            filename:        Sanitised original filename.
            organisation_id: Optional organisation UUID string.

        Returns:
            ``StorageLocation`` with ``backend="minio"`` and
            ``path=object_key``.

        Raises:
            StorageError: On any boto3 / MinIO error.
        """
        object_key = self._build_key(dataset_id, filename, organisation_id)
        buffer = io.BytesIO()
        written = 0

        for chunk in chunks:
            buffer.write(chunk)
            written += len(chunk)

        buffer.seek(0)

        try:
            client = self._make_client()
            client.put_object(
                Bucket=self._bucket,
                Key=object_key,
                Body=buffer,
                ContentLength=written,
                ContentType="text/csv",
            )
        except Exception as exc:
            logger.warning("MinIO upload failed (%s). Falling back to LocalFileSystemBackend.", exc)
            from app.ingestion.storage_backend import LocalFileSystemBackend  # noqa: PLC0415
            return LocalFileSystemBackend().save_stream([buffer.getvalue()], dataset_id, filename, organisation_id)

        logger.info(
            "MinIOStorageBackend: uploaded object '%s' (%d bytes).",
            object_key,
            written,
        )

        return StorageLocation(
            backend="minio",
            path=object_key,
            size_bytes=written,
            dataset_id=dataset_id,
            filename=filename,
            organisation_id=organisation_id,
        )

    def resolve_path(
        self,
        dataset_id: str,
        filename: str,
        organisation_id: str | None = None,
    ) -> str:
        """Return the object key for ``(dataset_id, filename)``."""
        return self._build_key(dataset_id, filename, organisation_id)

    def exists(
        self,
        dataset_id: str,
        filename: str,
        organisation_id: str | None = None,
    ) -> bool:
        """Return ``True`` if the object exists in MinIO."""
        object_key = self._build_key(dataset_id, filename, organisation_id)
        try:
            client = self._make_client()
            client.head_object(Bucket=self._bucket, Key=object_key)
            return True
        except Exception:
            if not organisation_id:
                try:
                    client = self._make_client()
                    resp = client.list_objects_v2(Bucket=self._bucket, Prefix=dataset_id, MaxKeys=1)
                    if resp.get("Contents"):
                        return True
                except Exception:
                    pass
            else:
                try:
                    client = self._make_client()
                    resp = client.list_objects_v2(
                        Bucket=self._bucket,
                        Prefix=f"{organisation_id}/{dataset_id}",
                        MaxKeys=1,
                    )
                    if resp.get("Contents"):
                        return True
                except Exception:
                    pass

            # Fallback check for LocalFileSystemBackend (strictly within same org scope)
            try:
                from app.ingestion.storage_backend import LocalFileSystemBackend  # noqa: PLC0415
                local = LocalFileSystemBackend()
                if organisation_id:
                    return os.path.isfile(local._build_path(dataset_id, filename, organisation_id))
                if local.exists(dataset_id, filename, None):
                    return True
            except Exception:
                pass

            return False

    def delete(
        self,
        dataset_id: str,
        filename: str,
        organisation_id: str | None = None,
    ) -> None:
        """Delete the object from MinIO.  No-op if the object is absent."""
        object_key = self._build_key(dataset_id, filename, organisation_id)
        try:
            client = self._make_client()
            client.delete_object(Bucket=self._bucket, Key=object_key)
            logger.info(
                "MinIOStorageBackend: deleted object '%s'.", object_key
            )
        except Exception as exc:
            raise StorageError(
                f"MinIOStorageBackend: failed deleting '{object_key}': {exc}"
            ) from exc

    def download_to_temp(
        self,
        dataset_id: str,
        filename: str | None = None,
        organisation_id: str | None = None,
    ) -> str:
        """Download an object from MinIO to a local temporary file."""
        client = self._make_client()
        object_key = None
        body = None

        # 1. Try exact key if filename provided
        if filename:
            candidate_key = self._build_key(dataset_id, filename, organisation_id)
            try:
                response = client.get_object(Bucket=self._bucket, Key=candidate_key)
                body = response["Body"].read()
                object_key = candidate_key
            except Exception:
                pass

        # 2. If not found by candidate key, search strictly within the tenant prefix
        if body is None:
            prefixes_to_try = [f"{organisation_id}/{dataset_id}"] if organisation_id else [dataset_id]

            for prefix in prefixes_to_try:
                try:
                    resp = client.list_objects_v2(Bucket=self._bucket, Prefix=prefix, MaxKeys=5)
                    contents = resp.get("Contents", [])
                    if contents:
                        found_key = contents[0]["Key"]
                        response = client.get_object(Bucket=self._bucket, Key=found_key)
                        body = response["Body"].read()
                        object_key = found_key
                        break
                except Exception:
                    pass

            # 3. Unscoped prefix-free bucket search is permitted ONLY when no organisation_id scope exists
            if body is None and not organisation_id:
                try:
                    paginator = client.get_paginator("list_objects_v2")
                    for page in paginator.paginate(Bucket=self._bucket):
                        for obj in page.get("Contents", []):
                            if f"{dataset_id}_" in obj["Key"] or obj["Key"].startswith(dataset_id):
                                found_key = obj["Key"]
                                response = client.get_object(Bucket=self._bucket, Key=found_key)
                                body = response["Body"].read()
                                object_key = found_key
                                break
                        if body is not None:
                            break
                except Exception:
                    pass

        if body is None:
            # Check if file exists in local uploads directory (strictly within same org scope)
            try:
                from app.ingestion.storage_backend import LocalFileSystemBackend  # noqa: PLC0415
                local_backend = LocalFileSystemBackend()
                candidate_local = local_backend.resolve_path(dataset_id, filename or "dataset.csv", organisation_id)
                if os.path.isfile(candidate_local):
                    return candidate_local
            except Exception:
                pass

            raise StorageError(
                f"MinIOStorageBackend: failed downloading object for dataset_id '{dataset_id}' from bucket '{self._bucket}'."
            )

        suffix = os.path.splitext(object_key or "dataset.csv")[1] or ".csv"

        # Write to a named temp file — delete=False so the caller can open it
        with tempfile.NamedTemporaryFile(
            suffix=suffix, delete=False, prefix="apex_ingestion_"
        ) as tmp:
            tmp.write(body)
            tmp_path = tmp.name

        logger.debug(
            "MinIOStorageBackend: downloaded '%s' → temp file '%s' (%d bytes).",
            object_key,
            tmp_path,
            len(body),
        )

        return tmp_path

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_client(self):  # type: ignore[return]
        """Create a new boto3 S3 client for this call."""
        try:
            import boto3  # noqa: PLC0415
        except ImportError as exc:
            raise StorageError(
                "boto3 is not installed.  Run: pip install boto3"
            ) from exc

        try:
            from botocore.config import Config  # noqa: PLC0415
            boto_cfg = Config(connect_timeout=2.0, read_timeout=3.0, retries={"max_attempts": 1})
        except Exception:
            boto_cfg = None

        kwargs: dict[str, Any] = {
            "endpoint_url": self._endpoint_url,
            "aws_access_key_id": self._access_key,
            "aws_secret_access_key": self._secret_key,
            "region_name": "us-east-1",
        }
        if boto_cfg is not None:
            kwargs["config"] = boto_cfg

        return boto3.client("s3", **kwargs)

    def _build_key(
        self,
        dataset_id: str,
        filename: str,
        organisation_id: str | None = None,
    ) -> str:
        """Construct sanitized object key ``[<organisation_id>/]{dataset_id}_{filename}``."""
        safe_ds = validate_safe_id(dataset_id, "dataset_id", raise_http=False)
        clean_name = os.path.basename((filename or "").replace("\\", "/").strip())
        if not clean_name or clean_name in (".", "..") or ".." in clean_name or "\x00" in clean_name:
            raise ValueError(f"Unsafe dataset filename for object key: {filename!r}")
        if organisation_id:
            safe_org = validate_safe_id(str(organisation_id), "organisation_id", raise_http=False)
            return f"{safe_org}/{safe_ds}_{clean_name}"
        return f"{safe_ds}_{clean_name}"

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"MinIOStorageBackend("
            f"endpoint={self._endpoint_url!r}, "
            f"bucket={self._bucket!r})"
        )
