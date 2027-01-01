"""What the owner can stop in every desktop app without a new release, and the versions they may run.

The cloud keeps the switches (Admin, Settings) and answers every check-in with them. Each app keeps
the last answer, so a switch reaches an open app within `account.CHECK_EVERY`, and AI calls at once.
"""

import json
import re
from datetime import datetime

from sqlmodel import Session

from musai import audit, paths, releases
from musai.models import AppSetting

KEY = "desktop_switches"
AI, SCHEDULED, SEGA = "ai", "scheduled_work", "sega_save"
NAMES = (AI, SCHEDULED, SEGA)
#: Who may use MUS+AI with their own AI (`musai/own_ai`): the owner until they open it. Apart from `off`, because a cloud
#: that says nothing about it must not open it.
OWNER, EVERYONE, NOBODY = OWN_AI = ("owner", "everyone", "nobody")


def own_ai_for(choice, *, owner: bool) -> bool:
    return choice == EVERYONE or owner and choice != NOBODY


def read(sess: Session) -> dict:
    """`{"off": [...], "minimum": "0.1.0", "release": "0.2.0 <sha256>", "own_ai": "owner"}`. Nothing saved, or something
    unreadable, stops nothing and opens nothing."""
    row = sess.get(AppSetting, KEY)
    try:
        value = json.loads(row.value) if row else {}
        return {"off": [name for name in NAMES if name in value.get("off", ())], "minimum": str(value.get("minimum", "")),
                "release": str(value.get("release", "")), "own_ai": value["own_ai"] if value.get("own_ai") in OWN_AI else OWNER}
    except (ValueError, TypeError, AttributeError):
        return {"off": [], "minimum": "", "release": "", "own_ai": OWNER}


def save(sess: Session, *, actor: str, off=None, minimum: str | None = None, release: str | None = None,
         own_ai: str | None = None) -> None:
    """Audited; the caller commits."""
    value = read(sess)
    if off is not None:
        value["off"] = [name for name in NAMES if name in off]
    if minimum is not None:
        if minimum and number(minimum) is None:
            raise ValueError("Write a version such as 0.2.0.")
        value["minimum"] = minimum
    if release is not None:
        if release and releases.parse(release) is None:
            raise ValueError("Paste the whole release line: the version, a space and its fingerprint.")
        value["release"] = release
    if own_ai is not None:
        if own_ai not in OWN_AI:
            raise ValueError("Choose who may use their own AI.")
        value["own_ai"] = own_ai
    # Asking for a version nobody can download would leave every app closed.
    if value["minimum"] and (not value["release"] or too_old(value["release"], value["minimum"])):
        raise ValueError("The oldest version allowed can't be newer than the newest version.")
    row = sess.get(AppSetting, KEY) or AppSetting(key=KEY)
    row.value, row.updated_by, row.updated_at = json.dumps(value), actor, datetime.utcnow()
    sess.add(row)
    audit.log(sess, "settings.desktop_switches", actor=actor, env="prod", target=KEY, dry_run=False, detail=value)


def number(version: str) -> tuple | None:
    """Something to compare versions by, "0.1.0-beta.5" included: before 0.1.0, after beta.4. A release line works too."""
    found = re.match(r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})(?:-([0-9A-Za-z.]{1,30}))?", version or "")
    if not found:
        return None
    *numbers, before = found.groups()
    return (*map(int, numbers), before is None,
            tuple((0, int(part), "") if part.isdecimal() else (1, 0, part) for part in (before or "").split(".")))


def too_old(version: str, minimum: str) -> bool:
    mine, needed = number(version), number(minimum)
    return bool(mine and needed and mine < needed)


def on(name: str) -> bool:
    """Whether this app may use it. Only the desktop app is ever told to stop."""
    if paths.MODE != paths.DESKTOP:
        return True
    from musai.desktop import account

    return name not in (account.told().get("off") or ())
