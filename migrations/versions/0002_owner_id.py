"""add owner_id to video_projects

任务归属字段，用于隔离不同调用方的任务，防止越权读取。
为 NULL 表示历史数据或未启用鉴权。

Revision ID: 0002_owner_id
Revises: 0001_initial
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_owner_id"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "video_projects",
        sa.Column("owner_id", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_video_projects_owner_id", "video_projects", ["owner_id"])


def downgrade() -> None:
    op.drop_index("ix_video_projects_owner_id", table_name="video_projects")
    op.drop_column("video_projects", "owner_id")
