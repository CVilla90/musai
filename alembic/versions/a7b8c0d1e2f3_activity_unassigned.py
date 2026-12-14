"""Remember an instructor's choice to leave an activity unassigned."""

import sqlalchemy as sa
from alembic import op

revision = "a7b8c0d1e2f3"
down_revision = "f6a7b8c0d1e2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "activity_unassigned",
        sa.Column("activity_id", sa.Integer(), sa.ForeignKey("activity.id", ondelete="CASCADE"), primary_key=True),
    )


def downgrade():
    op.drop_table("activity_unassigned")
