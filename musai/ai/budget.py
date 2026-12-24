"""Daily AI spend budgets, per actor.

Two tiers, and the admin tier is a ceiling too — not an exemption. The scenario this exists
for is not only "another professor hammers the assistant"; it is equally "a faulty tool sends
The owner's own session into a loop at 3am". Both are capped, just at different heights.

Enforcement is deliberately BEFORE the call (`check`) and accounting AFTER (`record`), so a
single very expensive request can overshoot its cap once but never twice. That's the honest
trade: we cannot know a request's cost until it has run.

`actor` is a namespaced key so the same ledger serves every surface:
    web:carlos          the cockpit assistant
    wa:526140000000     a WhatsApp sender
"""

from datetime import date, datetime
from typing import Optional

from sqlalchemy import update
from sqlalchemy.dialects import postgresql, sqlite
from sqlmodel import Session, select

from musai.ai.gemini import prices_for
from musai.config import settings
from musai.models import AiUsage
from musai.semesters import today_local


class Budget:
    """Resolved caps for one actor."""

    def __init__(self, is_admin: bool):
        self.is_admin = is_admin
        self.max_tokens = (settings.ai_daily_tokens_admin if is_admin
                           else settings.ai_daily_tokens_user)
        self.max_requests = (settings.ai_daily_requests_admin if is_admin
                             else settings.ai_daily_requests_user)


def _row(sess: Session, actor: str, day: Optional[date] = None) -> AiUsage:
    day = day or today_local()
    find = select(AiUsage).where(AiUsage.actor == actor, AiUsage.day == day)
    row = sess.exec(find).first()
    if row is None:  # two first requests of the day can arrive together: one creates it, both use it
        insert = postgresql.insert if sess.get_bind().dialect.name == "postgresql" else sqlite.insert
        sess.execute(insert(AiUsage).values(actor=actor, day=day).on_conflict_do_nothing())
        row = sess.exec(find).one()
    return row


def _add(sess: Session, row: AiUsage, **more: int) -> AiUsage:
    """Add to what the database has now, not to what was read: requests that run together all count."""
    sess.execute(update(AiUsage).where(AiUsage.id == row.id).values(
        updated_at=datetime.utcnow(), **{name: getattr(AiUsage, name) + n for name, n in more.items()}
    ).execution_options(synchronize_session=False))
    sess.refresh(row)
    return row


def usage_today(sess: Session, actor: str) -> AiUsage:
    return _row(sess, actor)


def used_up(sess: Session, actor: str, *, is_admin: bool = False) -> str:
    """Why `check` would refuse now, or "". Only looks: a page that says so is not a request that was refused."""
    from musai import metering

    budget = Budget(is_admin)
    row = sess.exec(select(AiUsage).where(AiUsage.actor == actor, AiUsage.day == today_local())).first()
    if (row.requests if row else 0) >= budget.max_requests:
        return "daily_requests"
    if (row.tokens_in + row.tokens_out if row else 0) >= budget.max_tokens:
        return "daily_tokens"
    return metering.check(sess, actor, is_admin=is_admin)[1]


def check(sess: Session, actor: str, *, is_admin: bool = False, max_requests: int = 0) -> tuple[bool, str]:
    """(allowed, reason). Call BEFORE spending. Records a block when it refuses."""
    budget = Budget(is_admin)
    row = _row(sess, actor)
    if row.requests >= (max_requests or budget.max_requests):
        _add(sess, row, blocked=1)
        return False, "daily_requests"
    if (row.tokens_in + row.tokens_out) >= budget.max_tokens:
        _add(sess, row, blocked=1)
        return False, "daily_tokens"
    # Every AI path calls this check, so the one-time pilot credit is enforced here too.
    from musai import metering

    allowed, reason = metering.check(sess, actor, is_admin=is_admin)
    if not allowed:
        _add(sess, row, blocked=1)
        return False, reason
    return True, ""


def record(sess: Session, actor: str, result) -> AiUsage:
    """Book what a call actually cost. `result` is an `ai.gemini.AiResult`."""
    return _add(sess, _row(sess, actor), requests=max(1, getattr(result, "calls", 1)),
                tokens_in=getattr(result, "tokens_in", 0), tokens_out=getattr(result, "tokens_out", 0),
                errors=0 if getattr(result, "ok", False) else 1)


def summary(sess: Session, actor: str, *, is_admin: bool = False) -> dict:
    """Human-readable budget state, for the cockpit and for logs."""
    budget = Budget(is_admin)
    row = _row(sess, actor)
    used = row.tokens_in + row.tokens_out
    # Priced at the configured default model; a profile override would shift this slightly.
    pin, pout = prices_for(settings.gemini_model)
    usd = None
    if pin > 0 or pout > 0:
        usd = round((row.tokens_in / 1e6) * pin + (row.tokens_out / 1e6) * pout, 4)
    return {
        "actor": actor,
        "day": str(row.day),
        "requests": row.requests,
        "requests_cap": budget.max_requests,
        "tokens": used,
        "tokens_cap": budget.max_tokens,
        "tokens_pct": round(100 * used / budget.max_tokens, 1) if budget.max_tokens else 0.0,
        "errors": row.errors,
        "blocked": row.blocked,
        "estimated_usd": usd,
    }
