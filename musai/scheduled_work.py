"""The owner's "Scheduled work" switch (December 13, 2026).

Scheduled work is everything MUS+AI does later on its own: opening late-submission windows
after a deadline, and grading (optionally saving to SEGA) at period deadlines. It ships **off**:
the pilot runs on Replit Autoscale with no scheduled deployment, so nothing can promise to run
on time.

While it is off:
* nothing new can be scheduled (the Dates tab shows those options as unavailable, and the
  server strips them from any submitted plan);
* nothing already scheduled runs. It is kept, not deleted.

When it is turned on again, grading runs that came due while it was off go to "needs review"
instead of running late (`scheduled_grading.tick`). Late windows that already closed expire on
their own.

In the desktop app there is no owner's switch and it is always on: work runs on the professor's own
computer, catches up when the computer was off, and asks first (`musai/desktop/scheduler.py`).
"""

import json
from datetime import datetime
from typing import Optional

from sqlmodel import Session

from musai import audit, paths, switches
from musai.db import engine
from musai.models import AppSetting

KEY = "scheduled_work"


def status(sess: Optional[Session] = None) -> dict:
    """`{"enabled": bool, "since": datetime | None}`. No row, or an unreadable one, means off."""
    if paths.MODE == paths.DESKTOP:
        return {"enabled": switches.on(switches.SCHEDULED), "since": None}
    if sess is None:
        with Session(engine) as own:
            return status(own)
    row = sess.get(AppSetting, KEY)
    try:
        value = json.loads(row.value) if row else {}
        since = datetime.fromisoformat(value["since"]) if value.get("since") else None
        return {"enabled": value.get("enabled") is True, "since": since}
    except (ValueError, TypeError, AttributeError):
        return {"enabled": False, "since": None}


def enabled(sess: Optional[Session] = None) -> bool:
    try:
        return status(sess)["enabled"]
    except Exception:  # a missing table (an old local database) means off
        return False


def set_enabled(sess: Session, on: bool, *, actor: str) -> None:
    """Turn scheduled work on or off. Audited; the caller commits."""
    now = datetime.utcnow()
    row = sess.get(AppSetting, KEY) or AppSetting(key=KEY)
    row.value = json.dumps({"enabled": bool(on), "since": now.isoformat() if on else None})
    row.updated_by, row.updated_at = actor, now
    sess.add(row)
    audit.log(sess, "settings.scheduled_work", actor=actor, env="prod", target=KEY, dry_run=False,
              detail={"enabled": bool(on)})
