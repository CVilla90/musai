"""Whether a course is graduate, which is passed with 8 instead of 7. No row: the course's name says it.

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op

revision = "f8a9b0c1d2e3"
down_revision = "e7f8a9b0c1d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "course_program",
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("course.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("graduate", sa.Boolean(), nullable=False),
        if_not_exists=True,  # a development database makes its new tables from the models
    )


def downgrade() -> None:
    op.drop_table("course_program")
