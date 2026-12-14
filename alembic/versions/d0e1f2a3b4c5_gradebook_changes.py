"""Keep manual gradebook activities, mark history, and import proposals."""

from alembic import op

from musai.models import GradebookEnrollment, GradebookItem, GradebookMark, GradebookProposal

revision = "d0e1f2a3b4c5"
down_revision = "c9d0e1f2a3b4"
branch_labels = None
depends_on = None

TABLES = (GradebookItem, GradebookMark, GradebookEnrollment, GradebookProposal)


def upgrade():
    for model in TABLES:
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    for model in reversed(TABLES):
        model.__table__.drop(op.get_bind())
