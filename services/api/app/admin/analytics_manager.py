"""Analytics Manager — V7B.

Generates read-only, real-time global platform analytics from PostgreSQL,
model/deployment registries, and local/object upload storage.
"""

from __future__ import annotations

import logging
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.dataset import Dataset
from app.models.job import Job
from app.models.local_deployment import LocalDeployment
from app.models.organisation import Organisation
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.admin import AnalyticsSummary

logger = logging.getLogger("apex_ml.admin.analytics")


def _count_registered_models() -> int:
    try:
        from app.ml.model_registry import list_models

        return len(list_models(limit=100_000))
    except Exception as exc:
        logger.debug("Could not count registered models: %s", exc)
        return 0


def _count_v6a_deployments() -> int:
    try:
        from app.ml.deployment_registry import list_v6a_deployments

        return len(list_v6a_deployments(limit=100_000))
    except Exception as exc:
        logger.debug("Could not count V6A deployments: %s", exc)
        return 0


def _compute_local_storage_bytes() -> int:
    upload_root = settings.upload_dir
    if not upload_root or not os.path.isdir(upload_root):
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(upload_root):
        for fname in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fname))
            except OSError:
                continue
    return total


async def generate_global_analytics(db: AsyncSession) -> AnalyticsSummary:
    """Compute real-time platform-wide analytics across DB, registries, and disk."""
    total_orgs = (await db.scalar(select(func.count()).select_from(Organisation))) or 0
    total_workspaces = (await db.scalar(select(func.count()).select_from(Workspace))) or 0
    total_users = (await db.scalar(select(func.count()).select_from(User))) or 0
    total_datasets = (await db.scalar(select(func.count()).select_from(Dataset))) or 0
    training_completed = (
        await db.scalar(
            select(func.count()).select_from(Job).where(Job.status == "COMPLETED")
        )
    ) or 0
    local_deployments = (
        await db.scalar(select(func.count()).select_from(LocalDeployment))
    ) or 0

    return AnalyticsSummary(
        total_organisations=int(total_orgs),
        total_workspaces=int(total_workspaces),
        total_users=int(total_users),
        total_datasets=int(total_datasets),
        total_models=_count_registered_models(),
        total_deployments=int(local_deployments) + _count_v6a_deployments(),
        storage_used_bytes=_compute_local_storage_bytes(),
        training_jobs_completed=int(training_completed),
    )
