"""How MUS+AI is used, in numbers per day.

Revision ID: c2d3e4f5a7b8
Revises: b1c2d3e4f5a7
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op

revision = "c2d3e4f5a7b8"
down_revision = "b1c2d3e4f5a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "use_count",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("device_id", sa.Integer(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("what", sa.String(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.UniqueConstraint("actor", "device_id", "day", "what", name="uq_use_count"),
        if_not_exists=True,  # a database made from the models already has it
    )
    op.create_index("ix_use_count_day", "use_count", ["day"], if_not_exists=True)


def downgrade() -> None:
    op.drop_table("use_count")
