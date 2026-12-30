"""MUS+AI's comment to the student, saved in Moodle beside the mark (the owner, December 30, 2026).

A checkbox in Settings, on until the professor turns it off. While it is on, every path sends the comments, scheduled
grading too: "if the professor leaves that checked is because they want automation".

A draft carries `for_student` when its text was written for the student. Without it, the text explains the mark to
the professor and never leaves MUS+AI, whatever the checkbox says later.

A mark never waits for its comment: when Moodle doesn't show the comment afterwards, the mark is saved all the same
and the run says how many comments are missing.

In a forum the comment is a reply to the student's post, because Moodle keeps only the number of a whole-forum grade.
It is private (that student and the course's teachers) until the professor chooses otherwise in Settings. A draft
carries `public` when its text was written for the whole group; only those are ever posted for everyone.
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


def private(sess: Session, professor_id: int) -> bool:
    """Whether a forum comment is a private reply. Only a clear "no" makes it public."""
    row = sess.get(AppSetting, _key(professor_id))
    try:
        return json.loads(row.value).get("forum_private") is not False if row else True
    except (ValueError, TypeError, AttributeError):
        return True


def audience(sess: Session, professor_id: int) -> tuple[bool, bool]:
    """`(comments go to students, forum comments are private)`, as `asked` and `settle` take them."""
    return wanted(sess, professor_id), private(sess, professor_id)


def save(sess: Session, professor_id: int, send: bool, *, actor: str, forum_private: bool | None = None) -> None:
    """Keep the choices; `forum_private` None leaves that one as it is. The caller commits."""
    keep = private(sess, professor_id) if forum_private is None else bool(forum_private)
    row = sess.get(AppSetting, _key(professor_id)) or AppSetting(key=_key(professor_id))
    row.value = json.dumps({"send": bool(send), "forum_private": keep})
    row.updated_by, row.updated_at = actor, datetime.utcnow()
    sess.add(row)


def asked(send: bool, modname: str | None, forum_private: bool = True) -> dict:
    """What a drafter is told about who reads its text."""
    if not send:
        return {}
    return {"for_student": True} | ({"public": True} if modname == "forum" and not forum_private else {})


def settle(plans: list[dict], send: bool, forum_private: bool = True) -> list[dict]:
    """The checkboxes as they are when the marks are saved. They only ever narrow who reads a preview's comments: a
    text written for one student stays private even if the professor has since made forum comments public."""
    drop = ({"public"} if forum_private else set()) if send else {"for_student", "public"}
    return [{key: value for key, value in plan.items() if key not in drop} for plan in plans]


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
