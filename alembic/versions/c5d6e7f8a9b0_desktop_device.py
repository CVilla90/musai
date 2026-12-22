"""Computers signed in to the desktop app.

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-12-22
"""

import sqlalchemy as sa
from alembic import op

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "desktop_device",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("professor_id", sa.Integer(), sa.ForeignKey("professor.id"), nullable=False),
        sa.Column("secret_hash", sa.String(), nullable=True),
        sa.Column("code_hash", sa.String(), nullable=True),
        sa.Column("challenge", sa.String(), nullable=True),
        sa.Column("code_expires_at", sa.DateTime(), nullable=True),
        sa.Column("app_version", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_desktop_device_professor_id", "desktop_device", ["professor_id"])
    op.create_index("ix_desktop_device_secret_hash", "desktop_device", ["secret_hash"], unique=True)
    op.create_index("ix_desktop_device_code_hash", "desktop_device", ["code_hash"], unique=True)


def downgrade() -> None:
    op.drop_table("desktop_device")
