"""Remember each professor's cockpit filters."""

import sqlalchemy as sa
from alembic import op

revision = "a1b2c3d4e5f7"
down_revision = "a0b1c2d3e4f5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "professor_cockpit_filters",
        sa.Column("professor_id", sa.Integer(), sa.ForeignKey("professor.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("semester", sa.String(), nullable=False),
        sa.Column("space", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("level", sa.String(), nullable=False),
        sa.Column("faculty", sa.String(), nullable=False),
    )


def downgrade():
    op.drop_table("professor_cockpit_filters")
