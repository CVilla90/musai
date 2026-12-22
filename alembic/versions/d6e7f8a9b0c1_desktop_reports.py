"""How far the cloud has read each computer's reports.

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
Create Date: 2026-12-22
"""

import sqlalchemy as sa
from alembic import op

revision = "d6e7f8a9b0c1"
down_revision = "c5d6e7f8a9b0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("jobs_read", "events_read"):
        op.add_column("desktop_device", sa.Column(name, sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("desktop_device") as table:
        table.drop_column("events_read")
        table.drop_column("jobs_read")
