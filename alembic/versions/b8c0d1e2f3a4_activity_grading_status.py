"""Keep the latest checked Moodle grading counts for an activity."""

import sqlalchemy as sa
from alembic import op

revision = "b8c0d1e2f3a4"
down_revision = "a7b8c0d1e2f3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "activity_grading_status",
        sa.Column("activity_id", sa.Integer(), sa.ForeignKey("activity.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("moodle_host", sa.String(), nullable=False),
        sa.Column("moodle_course_id", sa.String(), nullable=False),
        sa.Column("moodle_cmid", sa.Integer(), nullable=False),
        sa.Column("moodle_modname", sa.String(), nullable=False),
        sa.Column("submitted", sa.Integer(), nullable=False),
        sa.Column("graded", sa.Integer(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("activity_grading_status")
