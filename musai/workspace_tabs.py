"""Which tabs a professor sees in a course (the owner, December 22, 2026: "an even much more simple" view).

Three are always there: Course Assistant, Scheduled and History. The others work as before and stay
reachable by link; they are out of the menu until the professor turns them on in Settings.

One row of `app_setting` per professor holds the choice, so there is no new table: nobody has one
until they change something.
"""

import json
from datetime import datetime

from sqlmodel import Session

from musai.models import AppSetting

CORE = ("content", "scheduled", "history")
OPTIONAL = ("overview", "activities", "weights", "dates", "grades", "gradebook", "transfer", "messages")

#: Each tab's color, as a hue in degrees, close to the color of the page it opens. Professors learn a tab by
#: its color, so a hue never changes once it has shipped, and no two tabs of the menu are closer than 20°.
#: The Course Assistant is the exception: its icon is the logo, so it wears the logo's blue, next to Overview's.
HUES = {"content": 255, "scheduled": 325, "history": 162, "overview": 255, "activities": 185, "weights": 100,
        "dates": 295, "grades": 140, "gradebook": 220, "transfer": 65, "messages": 0}


def _key(professor_id: int) -> str:
    return f"tabs:{professor_id}"


def shown(sess: Session, professor_id: int) -> tuple[str, ...]:
    """The optional tabs this professor turned on, in menu order. None until they choose."""
    row = sess.get(AppSetting, _key(professor_id))
    try:
        chosen = json.loads(row.value)["shown"] if row else []
        return tuple(key for key in OPTIONAL if key in chosen)
    except (ValueError, TypeError, KeyError):
        return ()


def save(sess: Session, professor_id: int, chosen: list[str], *, actor: str) -> tuple[str, ...]:
    """Keep the choice. Names that are not an optional tab are dropped. The caller commits."""
    row = sess.get(AppSetting, _key(professor_id)) or AppSetting(key=_key(professor_id))
    kept = tuple(key for key in OPTIONAL if key in chosen)
    row.value = json.dumps({"shown": kept})
    row.updated_by, row.updated_at = actor, datetime.utcnow()
    sess.add(row)
    return kept
