"""The drafts of a grading preview, as the professor leaves them before saving (the owner, December 30, 2026).

A preview keeps its drafts in the job that made them. The professor may change a mark or the comment to the student;
saving takes exactly what the page showed (`seal`), once.
"""

import hmac
import json
from decimal import Decimal, InvalidOperation

from musai.grading import comments

GONE = "These drafts can't be saved any more. Ask for a new preview."
STALE = "These drafts, or your settings for comments, changed after you opened this page. Look at them again, then save."
CHANGED = "The course's activities changed since this preview. Ask for a new one."
EDITED = "You changed these drafts on the Grades page. Save them from there."
MARK = "Write a mark from 0 to {maximum}."
LONG = "A comment can have up to {count} letters."
NOT_SENT = "This draft has no comment for the student. Turn comments on in Settings and ask for a new preview."
CONFIRM = "Confirm that you reviewed the preview before saving marks."

WORDS = (GONE, STALE, CHANGED, EDITED, MARK, LONG, NOT_SENT, CONFIRM)


class Refused(ValueError):
    """Why, as one of `WORDS`, with the values for its gaps."""

    def __init__(self, text: str, **values):
        super().__init__(text)
        self.text, self.values = text, values


def ready(job: dict) -> bool:
    """A finished preview whose drafts nobody saved yet."""
    return (job["status"] == "done" and job["params"].get("mode") in ("preview", "preview_and_check")
            and bool(job["params"].get("targets")) and not job["result"].get("applied")
            and any(result.get("plans") for result in (job["result"].get("activities") or {}).values()))


def edited(job: dict) -> bool:
    return any(plan.get("drafted") for result in (job["result"].get("activities") or {}).values()
               for plan in result.get("plans") or ())


def seal(job: dict, secret: str, audience: tuple[bool, bool]) -> str:
    """The marks and comments on the page, and who reads them (`comments.audience`), so a save never takes others."""
    shown = [[activity_id, [[str(plan.get("proposed_grade")), comments.of(plan)] for plan in result.get("plans") or ()]]
             for activity_id, result in sorted((job["result"].get("activities") or {}).items())]
    return hmac.digest(secret.encode(), b"grading-drafts:" + json.dumps([job["id"], shown, audience]).encode(), "sha256").hex()


def _mark(text: str, maximum) -> Decimal:
    try:
        mark, top = Decimal(text.strip().replace(",", ".")), Decimal(str(maximum))
    except InvalidOperation:
        raise Refused(MARK, maximum=maximum) from None
    if not mark.is_finite() or not 0 <= mark <= top:
        raise Refused(MARK, maximum=maximum)
    return mark.quantize(Decimal("0.01")).normalize() + 0


def change(plan: dict, *, mark: str | None, comment: str | None) -> dict:
    """The draft with the professor's mark and comment. What MUS+AI wrote stays in `drafted`."""
    new = dict(plan)
    if mark is not None:
        value = _mark(mark, plan.get("maximum_points"))
        new["proposed_grade"] = f"{value:f}" if isinstance(plan.get("proposed_grade"), str) else float(value)
    if comment is not None:
        if not plan.get("for_student"):
            raise Refused(NOT_SENT)
        words = comment.replace("\r\n", "\n").strip()
        if len(words) > comments.LIMIT:
            raise Refused(LONG, count=f"{comments.LIMIT:,}")
        new["proposed_feedback"] = words
    drafted = plan.get("drafted") or {key: plan.get(key) for key in ("proposed_grade", "proposed_feedback", "instructor_note")}
    before = Decimal(str(drafted["proposed_grade"]))
    same = before == Decimal(str(new["proposed_grade"]))
    # The Gradebook's note explains the AI's mark: with another mark it says whose it is.
    new["instructor_note"] = drafted["instructor_note"] if same else "\n".join(filter(None, (
        drafted["instructor_note"], f"Mark set by the professor: {new['proposed_grade']} (draft: {drafted['proposed_grade']}).")))
    new.pop("drafted", None)
    if not (same and new.get("proposed_feedback") == drafted["proposed_feedback"]):
        new["drafted"] = drafted
    return new
