"""Add Moodle source preferences and course faculty labels."""

import sqlalchemy as sa
from alembic import op

revision = "a0b1c2d3e4f5"
down_revision = "f1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "professor_moodle_sources",
        sa.Column("professor_id", sa.Integer(), sa.ForeignKey("professor.id"), primary_key=True),
        sa.Column("hosts", sa.String(), nullable=False),
    )
    op.create_table(
        "course_faculty",
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("course.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
    )


def downgrade():
    op.drop_table("course_faculty")
    op.drop_table("professor_moodle_sources")
