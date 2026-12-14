"""Keep the instructor's choice of who grades an activity."""

import sqlalchemy as sa
from alembic import op

revision = "e5f6a7b8c0d1"
down_revision = "d4e5f6a7b8c0"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "activity_grading_override",
        sa.Column("activity_id", sa.Integer(), sa.ForeignKey("activity.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("method", sa.String(), nullable=False),
    )


def downgrade():
    op.drop_table("activity_grading_override")
