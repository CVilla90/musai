"""Keep the confirmed late window and its original assignment deadline."""

from alembic import op

from musai.models import LateActivityWindow

revision = "e1f2a3b4c5d6"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None


def upgrade():
    LateActivityWindow.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    LateActivityWindow.__table__.drop(op.get_bind())
