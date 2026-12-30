"""MUS+AI's comment to the student, saved in Moodle beside the mark (the owner, December 30, 2026).

A checkbox in Settings, on until the professor turns it off. While it is on, every path sends the comments, scheduled
grading too: "if the professor leaves that checked is because they want automation".

A draft carries `for_student` when its text was written for the student. Without it, the text explains the mark to
the professor and never leaves MUS+AI, whatever the checkbox says later.

A mark never waits for its comment: when Moodle has no place for the comment, or doesn't show it afterwards, the mark
is saved all the same and the run says how many comments are missing. Forums have no place for one (Moodle 4.5 keeps
only the number of a whole-forum grade).
"""

import html
import json
from datetime import datetime

from sqlmodel import Session

from musai.coursebuild import practice
from musai.models import AppSetting

#: The longest comment a professor can write, in letters.
LIMIT = 5_000


def _key(professor_id: int) -> str:
    return f"comments:{professor_id}"


def wanted(sess: Session, professor_id: int) -> bool:
    row = sess.get(AppSetting, _key(professor_id))
    try:
        return bool(json.loads(row.value)["send"]) if row else True
    except (ValueError, TypeError, KeyError):
        return False  # a choice that can't be read never sends anything to students


def save(sess: Session, professor_id: int, send: bool, *, actor: str) -> None:
    """Keep the choice. The caller commits."""
    row = sess.get(AppSetting, _key(professor_id)) or AppSetting(key=_key(professor_id))
    row.value = json.dumps({"send": bool(send)})
    row.updated_by, row.updated_at = actor, datetime.utcnow()
    sess.add(row)


def asked(send: bool, modname: str | None) -> dict:
    """What a drafter is told, for an activity where Moodle has a place for the comment."""
    return {"for_student": True} if send and modname != "forum" else {}


def settle(plans: list[dict], send: bool) -> list[dict]:
    """The checkbox as it is when the marks are saved: off stops the comments of a preview made while it was on."""
    return plans if send else [{key: value for key, value in plan.items() if key != "for_student"} for plan in plans]


def of(plan: dict) -> str:
    """The comment this plan sends to the student, or nothing."""
    return str(plan.get("proposed_feedback") or "").strip() if plan.get("for_student") else ""


def to_html(text: str) -> str:
    """Moodle keeps these comments as HTML: a "<" would open a tag, and line breaks would disappear."""
    return html.escape(text.strip().replace("\r\n", "\n"), quote=False).replace("\n", "<br>")


def same(shown: str | None, sent: str) -> bool:
    """Whether Moodle shows what was sent. Its quick grading table writes `&lt;` back as "<"."""
    def clean(value):
        return " ".join((value or "").split())
    return clean(shown) in {clean(sent), clean(html.unescape(sent))}


def late(text: str) -> str:
    """The comment, saying why its mark is lower than the work deserved."""
    return text.rstrip() + ("\n\nLa entrega fue tardía, y la calificación ya incluye ese descuento."
                            if practice.in_spanish(text) else
                            "\n\nThis was handed in late, and the mark already includes that deduction.")
