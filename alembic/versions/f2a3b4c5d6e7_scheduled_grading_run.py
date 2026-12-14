"""Persist course grading runs authorized by the Dates schedule."""

from alembic import op

from musai.models import ScheduledGradingRun

revision = "f2a3b4c5d6e7"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None


def upgrade():
    ScheduledGradingRun.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    ScheduledGradingRun.__table__.drop(op.get_bind())
