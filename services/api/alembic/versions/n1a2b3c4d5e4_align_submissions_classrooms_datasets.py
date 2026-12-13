"""align submissions, classrooms, and datasets columns with ORM models

Revision ID: n1a2b3c4d5e4
Revises: m1a2b3c4d5e3
Create Date: 2026-12-13

Adds missing Submission draft/deployment/version/grade columns, aligns Classroom.code
nullability/index uniqueness, and makes Dataset.user_id nullable to match SET NULL FK.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "n1a2b3c4d5e4"
down_revision = "m1a2b3c4d5e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("submissions", sa.Column("code_draft", sa.Text(), nullable=True))
    op.add_column("submissions", sa.Column("active_deployment_id", sa.String(length=255), nullable=True))
    op.add_column(
        "submissions",
        sa.Column("version_count", sa.Integer(), server_default="1", nullable=False),
    )
    op.add_column("submissions", sa.Column("grade_score", sa.Float(), nullable=True))

    op.alter_column("classrooms", "code", existing_type=sa.String(length=50), nullable=True)
    op.drop_index("ix_classrooms_code", table_name="classrooms")
    op.create_index("ix_classrooms_code", "classrooms", ["code"], unique=False)

    op.alter_column("datasets", "user_id", existing_type=sa.Uuid(), nullable=True)


def downgrade() -> None:
    op.alter_column("datasets", "user_id", existing_type=sa.Uuid(), nullable=False)

    op.drop_index("ix_classrooms_code", table_name="classrooms")
    op.create_index("ix_classrooms_code", "classrooms", ["code"], unique=True)
    op.alter_column("classrooms", "code", existing_type=sa.String(length=50), nullable=False)

    op.drop_column("submissions", "grade_score")
    op.drop_column("submissions", "version_count")
    op.drop_column("submissions", "active_deployment_id")
    op.drop_column("submissions", "code_draft")
