"""initial schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-06
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "video_projects",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("style", sa.String(length=64), nullable=False, server_default="cinematic"),
        sa.Column("aspect_ratio", sa.String(length=16), nullable=False, server_default="16:9"),
        sa.Column("scene_count", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("output_url", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("meta", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_video_projects_created_at", "video_projects", ["created_at"])

    op.create_table(
        "scenes",
        sa.Column("project_id", sa.String(length=32), nullable=False),
        sa.Column("scene_index", sa.Integer(), nullable=False),
        sa.Column("narration", sa.Text(), nullable=False, server_default=""),
        sa.Column("image_prompt", sa.Text(), nullable=False, server_default=""),
        sa.Column("motion_prompt", sa.Text(), nullable=False, server_default=""),
        sa.Column("duration_seconds", sa.Float(), nullable=False, server_default="5"),
        sa.Column("image_url", sa.Text(), nullable=True),
        sa.Column("video_url", sa.Text(), nullable=True),
        sa.Column("audio_url", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["video_projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("project_id", "scene_index"),
    )


def downgrade() -> None:
    op.drop_table("scenes")
    op.drop_index("ix_video_projects_created_at", table_name="video_projects")
    op.drop_table("video_projects")
