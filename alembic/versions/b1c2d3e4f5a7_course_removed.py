"""Courses a professor took out of MUS+AI, so a refresh does not bring them back.

Revision ID: b1c2d3e4f5a7
Revises: a9b0c1d2e3f4
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op

revision = "b1c2d3e4f5a7"
down_revision = "a9b0c1d2e3f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    there = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("course")}
    for name, kind in (("removed_by", sa.Integer()), ("removed_at", sa.DateTime())):
        if name not in there:  # a database made from the models already has them
            op.add_column("course", sa.Column(name, kind, nullable=True))
    op.create_index("ix_course_removed_by", "course", ["removed_by"], if_not_exists=True)


def downgrade() -> None:
    with op.batch_alter_table("course") as table:
        table.drop_index("ix_course_removed_by")
        table.drop_column("removed_at")
        table.drop_column("removed_by")
