"""Pilot access review and usage added by hand.

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
Create Date: 2026-12-13

`professor.access` is "pending", "approved" or "banned". Accounts that already exist are
approved, so nobody who uses MUS+AI today is locked out; the server default is then removed so
only the application decides what a new row starts as ("pending").

`usage_grant` records each amount of usage the owner adds for a professor from the admin panel.
"""

import sqlalchemy as sa
from alembic import op

revision = "a3b4c5d6e7f8"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("professor", sa.Column("access", sa.String(), nullable=False,
                                         server_default="approved"))
    # In a batch because SQLite cannot alter a column in place; on Postgres it is one plain ALTER.
    with op.batch_alter_table("professor") as batch:
        batch.alter_column("access", existing_type=sa.String(), existing_nullable=False, server_default=None)
    op.create_index("ix_professor_access", "professor", ["access"])

    op.create_table(
        "usage_grant",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("micro_usd", sa.Integer(), nullable=False),
        sa.Column("granted_by", sa.String(), nullable=False),
        sa.Column("note", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_usage_grant_actor", "usage_grant", ["actor"])


def downgrade() -> None:
    op.drop_index("ix_usage_grant_actor", table_name="usage_grant")
    op.drop_table("usage_grant")
    op.drop_index("ix_professor_access", table_name="professor")
    op.drop_column("professor", "access")
