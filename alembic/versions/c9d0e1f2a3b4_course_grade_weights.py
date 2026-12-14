"""Store categories and grading-period weights per course."""

import sqlalchemy as sa
from alembic import op

revision = "c9d0e1f2a3b4"
down_revision = "b8c0d1e2f3a4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "course_grade_weights",
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("course.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("periods", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("course_grade_weights")
