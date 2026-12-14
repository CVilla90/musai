"""Immutable first-window grades and separate recovery proposals."""
from alembic import op
import sqlalchemy as sa

revision = "f1a2b3c4d5e6"
down_revision = "e0f1a2b3c4d5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("recovery_window",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("course.id"), nullable=False),
        sa.Column("partial_id", sa.Integer(), sa.ForeignKey("partial.id"), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("baseline_json", sa.String(), nullable=False),
        sa.Column("inspection_json", sa.String(), nullable=False),
        sa.Column("result_json", sa.String(), nullable=False),
        sa.Column("proposal_json", sa.String(), nullable=False))
    op.create_index("ix_recovery_window_course_id", "recovery_window", ["course_id"])


def downgrade():
    op.drop_index("ix_recovery_window_course_id", table_name="recovery_window")
    op.drop_table("recovery_window")
