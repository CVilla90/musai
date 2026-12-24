"""Messages to students approved in the chat and sent later by MUS+AI.

Revision ID: a9b0c1d2e3f4
Revises: f8a9b0c1d2e3
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op

revision = "a9b0c1d2e3f4"
down_revision = "f8a9b0c1d2e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scheduled_message",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("course.id", ondelete="CASCADE"), nullable=False),
        sa.Column("professor_id", sa.Integer(), sa.ForeignKey("professor.id"), nullable=False),
        sa.Column("chat_job", sa.Integer(), nullable=False, unique=True),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("check_at", sa.DateTime(), nullable=False),
        sa.Column("scope", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        if_not_exists=True,  # a development database makes its new tables from the models
    )
    for column in ("course_id", "due_at", "state"):
        op.create_index(f"ix_scheduled_message_{column}", "scheduled_message", [column], if_not_exists=True)


def downgrade() -> None:
    op.drop_table("scheduled_message")
