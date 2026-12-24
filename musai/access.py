"""Who may use MUS+AI during the pilot, and usage the owner adds by hand.

The pilot is invite-by-review (owner's decision, December 13, 2026). A verified professor
address that passes `web/auth._gate` gets a `Professor` row marked ``pending`` and sees the
"request sent" page until the owner approves it in the admin panel's Requests tab. A banned
account sees that same page again. The owner is always approved and cannot be banned.

Every change is written to `AuditLog` with ``dry_run=False``, because each one really happens.
"""

from __future__ import annotations

from datetime import date

from sqlmodel import Session, func, select

from musai import audit
from musai.config import settings
from musai.models import Professor, UsageGrant
from musai.semesters import day_start

PENDING, APPROVED, BANNED = "pending", "approved", "banned"
STATES = (PENDING, APPROVED, BANNED)

#: The amounts the owner can add at once, in micro-dollars. An allow-list, not a free field, so
#: a typo cannot grant $100.
GRANT_CHOICES = (500_000, 1_000_000, 2_000_000, 5_000_000)

# (from, action) -> to. Anything else is refused.
_TRANSITIONS = {
    (PENDING, "approve"): APPROVED,
    (PENDING, "decline"): BANNED,
    (APPROVED, "ban"): BANNED,
    (BANNED, "unban"): APPROVED,
}


def is_owner(email: str) -> bool:
    return settings.is_admin_email(email)


def status_of(prof: Professor) -> str:
    if is_owner(prof.email):
        return APPROVED
    return prof.access if prof.access in STATES else PENDING


def initial_status(email: str) -> str:
    return APPROVED if is_owner(email) else PENDING


def may_use(sess: Session, email: str) -> bool:
    """True when this signed-in address may use the cockpit. One indexed read per request."""
    if not settings.access_review or is_owner(email):
        return True
    value = sess.exec(select(Professor.access).where(Professor.email == (email or "").strip().lower())).first()
    return value == APPROVED


def change(sess: Session, prof: Professor, action: str, *, actor: str) -> str:
    """Apply one review action and audit it. Raises ValueError for anything not allowed."""
    if is_owner(prof.email):
        raise ValueError("The owner's access cannot be changed.")
    before = status_of(prof)
    after = _TRANSITIONS.get((before, action))
    if after is None:
        raise ValueError(f"Cannot {action} an account that is {before}.")
    prof.access = after
    sess.add(prof)
    audit.log(sess, f"access.{action}", actor=actor, target=f"professor:{prof.id}",
              dry_run=False, detail={"from": before, "to": after})
    if after == BANNED:
        from musai.professors import forget_moodle_sessions

        forget_moodle_sessions(sess, prof.email)
    return after


def grant(sess: Session, prof: Professor, micro_usd: int, *, actor: str, note: str = "") -> UsageGrant:
    """Add usage for one professor. Only amounts in `GRANT_CHOICES`; audited."""
    if micro_usd not in GRANT_CHOICES:
        raise ValueError("Choose one of the listed amounts.")
    row = UsageGrant(actor=prof.email, micro_usd=micro_usd, granted_by=actor, note=(note or "")[:200])
    sess.add(row)
    audit.log(sess, "usage.granted", actor=actor, target=f"professor:{prof.id}", dry_run=False,
              detail={"micro_usd": micro_usd})
    return row


def granted_micro_usd(sess: Session, email: str, since: date) -> int:
    """What the owner added by hand from that campus day on."""
    total = sess.exec(select(func.coalesce(func.sum(UsageGrant.micro_usd), 0))
                      .where(UsageGrant.actor == email, UsageGrant.created_at >= day_start(since))).one()
    return int(total or 0)


def pending_count(sess: Session) -> int:
    if not settings.access_review:
        return 0
    rows = sess.exec(select(Professor.email).where(Professor.access == PENDING)).all()
    return sum(1 for email in rows if not is_owner(email))
