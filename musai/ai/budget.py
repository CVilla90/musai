"""Whether an AI request may be made, and the count of what each one used.

A professor has one limit: the month's usage (`musai.metering`). SUSAI's phone numbers have a daily limit of
tokens and requests instead, and the owner's number has one too, because a faulty tool can loop there as well.

`check` comes before the call and `record` after it, so one very expensive request can pass its limit once, never
twice: nobody knows what a request costs until it has run.

`actor` says whose it is: a professor's email, or `wa:526140000000` for a WhatsApp sender.
"""

from datetime import date, datetime
from typing import Optional

from sqlalchemy import update
from sqlalchemy.dialects import postgresql, sqlite
from sqlmodel import Session, select

from musai.config import settings
from musai.models import AiUsage
from musai.semesters import today_local


class Budget:
    """The daily limits of one phone number."""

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

    if "@" in actor:
        return metering.check(sess, actor)[1]
    budget = Budget(is_admin)
    row = sess.exec(select(AiUsage).where(AiUsage.actor == actor, AiUsage.day == today_local())).first()
    if row and row.requests >= budget.max_requests:
        return "daily_requests"
    if row and row.tokens_in + row.tokens_out >= budget.max_tokens:
        return "daily_tokens"
    return ""


def check(sess: Session, actor: str, *, is_admin: bool = False) -> tuple[bool, str]:
    """(allowed, reason). Call BEFORE spending. Counts a refusal."""
    reason = used_up(sess, actor, is_admin=is_admin)
    if reason:
        _add(sess, _row(sess, actor), blocked=1)
    return not reason, reason


def record(sess: Session, actor: str, result) -> AiUsage:
    """Book what a call actually cost. `result` is an `ai.gemini.AiResult`."""
    return _add(sess, _row(sess, actor), requests=max(1, getattr(result, "calls", 1)),
                tokens_in=getattr(result, "tokens_in", 0), tokens_out=getattr(result, "tokens_out", 0),
                errors=0 if getattr(result, "ok", False) else 1)
