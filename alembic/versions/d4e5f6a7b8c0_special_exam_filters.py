"""Remember each professor's Special Exams view."""

import sqlalchemy as sa
from alembic import op

revision = "d4e5f6a7b8c0"
down_revision = "c3d4e5f6a7b9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "professor_special_exam_filters",
        sa.Column("professor_id", sa.Integer(), sa.ForeignKey("professor.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("semester", sa.String(), nullable=False),
        sa.Column("filters", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("professor_special_exam_filters")
