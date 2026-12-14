"""Save Activities and Grading views per professor and course."""

import sqlalchemy as sa
from alembic import op

revision = "f6a7b8c0d1e2"
down_revision = "e5f6a7b8c0d1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "course_activity_view",
        sa.Column("professor_id", sa.Integer(), sa.ForeignKey("professor.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("course.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tab", sa.String(), primary_key=True),
        sa.Column("filters", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("course_activity_view")
