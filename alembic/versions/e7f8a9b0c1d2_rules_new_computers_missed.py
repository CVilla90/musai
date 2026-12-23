"""The rules that computers set up from the models missed.

A new computer's tables are built from the models, not by these migrations, and until beta.6 the models left out
two unique rules and one index. Everywhere else they already exist, so nothing changes there.

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
Create Date: 2026-12-22
"""

from alembic import op

revision = "e7f8a9b0c1d2"
down_revision = "d6e7f8a9b0c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Without the rules, two requests at the same moment could each add a row. Keep the first count of the day
    # (the bill is kept apart, in usage_event) and the last password saved.
    op.execute("DELETE FROM ai_usage WHERE EXISTS (SELECT 1 FROM ai_usage AS other WHERE other.actor = ai_usage.actor "
               "AND other.day = ai_usage.day AND other.id < ai_usage.id)")
    op.execute("DELETE FROM professor_credential WHERE EXISTS (SELECT 1 FROM professor_credential AS other "
               "WHERE other.professor_id = professor_credential.professor_id "
               "AND other.system = professor_credential.system AND other.id > professor_credential.id)")
    op.create_index("ix_ai_usage_actor_day", "ai_usage", ["actor", "day"], unique=True, if_not_exists=True)
    op.create_index("ix_professor_credential_unique", "professor_credential", ["professor_id", "system"], unique=True,
                    if_not_exists=True)
    op.create_index("ix_audit_log_created_at", "audit_log", ["created_at"], if_not_exists=True)


def downgrade() -> None:
    pass  # the earlier migrations made them
