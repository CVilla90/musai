"""How long the cloud keeps what it records (the owner's decision, December 18, 2026).

Detailed usage and the daily counts of use stay 6 months, and error reports 90 days. Before old usage goes, two totals are kept: one plain
row per account, because the pilot credit is the sum of its usage and deleting would give credit back, and
monthly totals by kind with no professor in them, so semesters can still be compared.

Only the cloud does this: a professor's own computer keeps its own records.
"""
import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import delete
from sqlmodel import Session, func, select

from musai import audit, observability, paths
from musai.models import AppSetting, AuditLog, UsageEvent, UseCount
from musai.semesters import today_local

MONTHS, DAYS = 6, 90
#: The kind of an account's one row for everything older; `metering.LABELS` names it.
EARLIER = "earlier"
TOTALS = "usage_monthly_totals"
_SUMMED = ("tokens_in", "tokens_out", "seconds", "requests", "micro_usd")
_checked: date | None = None


def _months_ago(today: date) -> date:
    months = today.year * 12 + today.month - 1 - MONTHS
    return date(months // 12, months % 12 + 1, min(today.day, 28))


def clear(sess: Session, *, today: date | None = None) -> dict:
    """Fold old usage into its totals and delete it and the old error reports. The caller commits it all at once."""
    today = today or today_local()
    before = _months_ago(today)
    kept = sess.exec(select(AppSetting).where(AppSetting.key == TOTALS).with_for_update()).first()
    if kept is None:
        # Two requests at once: the second insert is refused by the key, and its whole transaction with it.
        kept = AppSetting(key=TOTALS, value="{}")
        sess.add(kept)
        sess.flush()
    sums = [func.sum(getattr(UsageEvent, name)) for name in _SUMMED]
    detailed = sess.exec(select(UsageEvent.day, UsageEvent.kind, func.count(UsageEvent.id), *sums).where(
        UsageEvent.day < before, UsageEvent.kind != EARLIER).group_by(UsageEvent.day, UsageEvent.kind)).all()
    if detailed:
        months = defaultdict(dict, json.loads(kept.value or "{}"))
        for day, kind, actions, *values in detailed:
            row = months[f"{day:%Y-%m}"].setdefault(kind, dict.fromkeys(("actions", *_SUMMED), 0))
            for name, value in zip(("actions", *_SUMMED), (actions, *values)):
                row[name] = round(row[name] + (value or 0), 2)
        kept.value, kept.updated_at = json.dumps(months, sort_keys=True), datetime.utcnow()
        sess.add(kept)
        accounts = sess.exec(select(UsageEvent.actor, func.max(UsageEvent.day), *sums).where(
            UsageEvent.day < before).group_by(UsageEvent.actor)).all()
        sess.exec(delete(UsageEvent).where(UsageEvent.day < before))
        for actor, last, *values in accounts:
            sess.add(UsageEvent(actor=actor, day=last, kind=EARLIER,
                                **{name: value or 0 for name, value in zip(_SUMMED, values)}))
    reports = sess.exec(delete(AuditLog).where(
        AuditLog.action.in_((observability.HTTP_ERROR, observability.AI_TURN)),
        AuditLog.created_at < datetime.combine(today - timedelta(days=DAYS), datetime.min.time()))).rowcount
    counts = sess.exec(delete(UseCount).where(UseCount.day < before)).rowcount
    told = {"usage_events": sum(row[2] for row in detailed), "error_reports": reports, "use_counts": counts}
    if any(told.values()):
        audit.log(sess, "retention_cleared", dry_run=False, detail={**told, "usage_before": before.isoformat()})
    return told


def now_and_then(engine) -> None:
    """Once a day, when the owner opens Admin. A failure waits for the next day and never stops the page."""
    global _checked
    if paths.MODE != paths.CLOUD or _checked == today_local():
        return
    _checked = today_local()
    try:
        with Session(engine) as sess:
            clear(sess)
            sess.commit()
    except Exception:
        logging.getLogger("uvicorn.error").warning("MUSAI could not clear old records", exc_info=True)
