"""activity Moodle identity — joins gradebook activities to Moodle submissions

Revision ID: e0f1a2b3c4d5
Revises: d9e0f1a2b3c4
Create Date: 2026-09-01

The gradebook export identifies an activity by its column name.  Moodle assignment files and
quick grading are addressed by the course-module id in `mod/assign/view.php?id=<cmid>`.  Names
are not unique enough to rediscover that id at write time, so it is captured when MUSAI reads
the course structure and stays nullable for legacy/manual rows.
"""

from alembic import op
import sqlalchemy as sa


revision = "e0f1a2b3c4d5"
down_revision = "d9e0f1a2b3c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("activity", sa.Column("moodle_cmid", sa.Integer(), nullable=True))
    op.add_column("activity", sa.Column("moodle_modname", sa.String(), nullable=True))
    op.create_index("ix_activity_moodle_cmid", "activity", ["moodle_cmid"])


def downgrade() -> None:
    op.drop_index("ix_activity_moodle_cmid", table_name="activity")
    op.drop_column("activity", "moodle_modname")
    op.drop_column("activity", "moodle_cmid")
