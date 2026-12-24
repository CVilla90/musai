"""The professor's choices for this computer, one JSON row in the app's own database."""

import json
from datetime import datetime

from sqlmodel import Session

from musai.db import engine
from musai.models import AppSetting

KEY = "desktop"
DEFAULTS = {
    "ask": True,       # ask before scheduled work starts
    "checked": False,  # the first-start checkup was shown
    "tray_told": False,  # told once that closing the window leaves MUS+AI running
    "share_use": True,  # tell the cloud how MUS+AI is used, in numbers per day (`musai/use_counts.py`)
    "who": "",         # who chose `ask` and `share_use`
}


def read() -> dict:
    with Session(engine) as sess:
        row = sess.get(AppSetting, KEY)
    try:
        saved = json.loads(row.value) if row else {}
    except ValueError:
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    return {name: saved[name] if type(saved.get(name)) is type(default) else default
            for name, default in DEFAULTS.items()}


def belong_to(email: str) -> None:
    """Another professor signed in on this computer: the choices that are personal start again."""
    before = read()["who"]
    if before != email:
        save(who=email, **({"ask": True, "share_use": True} if before else {}))


def save(**changes) -> dict:
    values = {**read(), **{name: value for name, value in changes.items() if name in DEFAULTS}}
    with Session(engine) as sess:
        row = sess.get(AppSetting, KEY) or AppSetting(key=KEY)
        row.value, row.updated_at = json.dumps(values), datetime.utcnow()
        sess.add(row)
        sess.commit()
    return values
