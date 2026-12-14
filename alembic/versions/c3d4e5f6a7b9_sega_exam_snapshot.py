"""Keep one SEGA special exam snapshot per professor and semester."""

import sqlalchemy as sa
from alembic import op

revision = "c3d4e5f6a7b9"
down_revision = "b2c3d4e5f6a8"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sega_exam_snapshot",
        sa.Column("professor_id", sa.Integer(), sa.ForeignKey("professor.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("semester_id", sa.Integer(), sa.ForeignKey("semester.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.Column("exams_json", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("sega_exam_snapshot")
