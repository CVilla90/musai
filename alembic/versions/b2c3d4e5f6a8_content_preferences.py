"""Persist the Content assistant defaults."""

import sqlalchemy as sa
from alembic import op

revision = "b2c3d4e5f6a8"
down_revision = "a1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "professor_content_preferences",
        sa.Column("professor_id", sa.Integer(), primary_key=True),
        sa.Column("hidden", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("auto_approve", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.ForeignKeyConstraint(["professor_id"], ["professor.id"], ondelete="CASCADE"),
    )


def downgrade():
    op.drop_table("professor_content_preferences")
