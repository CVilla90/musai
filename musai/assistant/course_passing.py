"""What the course is passed with, through the Course Assistant chat (December 23, 2026).

"Este curso es de maestría", "set the passing grade to 8": across UACH a course is passed with 7 in undergraduate
programs and 8 in graduate ones, so the request always means one of two answers, and it is read here, without another
AI call. The card says what changes; Approve saves it exactly as the Overview page does (`passing.choose`).
"""
from __future__ import annotations

import hmac
import json
import re

from musai.assistant.course_gradebook import turn as _turn
from musai.db import engine
from musai.grading import passing

GONE = "This proposal is no longer available. Ask the Course Assistant again."
CHANGED = "The passing grade changed since this proposal. Ask the Course Assistant again."
ASK = "At UACH, undergraduate courses are passed with 7 and graduate ones with 8. Which one is this course?"
OTHER = "At UACH a course is passed with 7 (undergraduate) or 8 (graduate), so {mark} can't be chosen. Which one is this course?"
NOTHING = "MUS+AI already uses {mark} as this course's passing grade."
TITLE = "**Passing grade: {before} → {after}** ({program})."
UNDERGRADUATE, GRADUATE = "undergraduate program", "graduate program"
EFFECT = ("The Gradebook's colors and filters, the partial grades' counts and my answers about who passes use it. "
          "Grades, Moodle and SEGA stay as they are.")
SEE = "See the Overview"
WORDS = (GONE, CHANGED, ASK, OTHER, NOTHING, TITLE, UNDERGRADUATE, GRADUATE, EFFECT, SEE)
_PENDING, _SETTLED = "Proposed a new passing grade, not saved:", "Passing grade saved:"

_NOT = (r"\b(?:no es|no son|no|isn t|isn't|is not|not|instead of|rather than|en vez de|en lugar de)\s+"
        r"(?:(?:con|with|de|del|la|el|un|una|a|an|the)\s+){0,2}")
_GRADUATE = r"\b(?:(?:post)?graduates?|masters?|master's|pos(?:t)?grados?|maestrias?|doctorados?|doctoral|phd)\b"
_UNDERGRADUATE = r"\b(?:undergraduates?|undergrad|bachelors?|bachelor's|licenciaturas?|pregrado|ingenierias?)\b"
_NUMBER = r"(?<![\w.,])(\d{1,3}(?:[.,]\d+)?)(?![\w%]|[.,]\d)"


def read(prompt: str) -> tuple[bool | None, str]:
    """(graduate?, a number that is neither 7 nor 8). None when the request doesn't settle it."""
    from musai.assistant.course_reader import _plain

    text = _plain(prompt)
    denied = {kind for kind, words in ((True, _GRADUATE), (False, _UNDERGRADUATE)) if re.search(_NOT + words, text)}
    text = re.sub(_NOT + rf"(?:{_GRADUATE}|{_UNDERGRADUATE}|{_NUMBER})", " ", text)
    text = re.sub(rf"\b(?:from|de|del)\s+{_NUMBER}(?=\s+(?:to|a|al)\b)", " ", text)  # "from 7 to 8"
    said = {kind for kind, words in ((True, _GRADUATE), (False, _UNDERGRADUATE)) if re.search(words, text)}
    if not said and len(denied) == 1:
        said = {not denied.pop()}
    marks = {float(number.replace(",", ".")) for number in re.findall(_NUMBER, text)}
    marks = {mark / 10 if mark > 10 else mark for mark in marks}
    other = sorted(marks - {passing.UNDERGRADUATE, passing.GRADUATE})
    said |= {mark == passing.GRADUATE for mark in marks if mark in (passing.UNDERGRADUATE, passing.GRADUATE)}
    if len(said) == 1:
        return said.pop(), ""
    return None, f"{other[0]:g}" if other and not said else ""


def _seal(course_id: int, professor_id: int, chat_job: int, card: dict) -> str:
    from musai.config import settings

    body = json.dumps([course_id, professor_id, chat_job, card["before"], card["graduate"]]).encode()
    return hmac.digest(settings.session_secret.encode(), b"passing-review:" + body, "sha256").hex()


def check(card: dict, course, professor, chat_job: int) -> bool:
    """The card is the one this chat turn proposed, unchanged."""
    try:
        expected = _seal(course.id, professor.id, chat_job, card)
    except (KeyError, TypeError):
        return False
    return bool(card.get("approval")) and hmac.compare_digest(str(card["approval"]).encode(), expected.encode())


def propose(*, professor, course, prompt: str, lang: str, chat_job: int) -> dict:
    from sqlmodel import Session

    from musai import i18n
    from musai.assistant.course_partials import UNAVAILABLE
    from musai.moodle_spaces import dates_and_gradebook

    def turn(text, memo, **extra):
        return {**_turn(text, memo, lang, **extra), "route": "passing"}

    if not dates_and_gradebook(professor, course):  # the save's own rule, so Approve never refuses the card
        return turn(i18n.translate(UNAVAILABLE, lang), "Said partial grades are unavailable: " + prompt)
    graduate, other = read(prompt)
    if graduate is None:
        return turn(i18n.translate(OTHER, lang, mark=other) if other else i18n.translate(ASK, lang),
                    "Asked whether this course is undergraduate (passes with 7) or graduate (8).")
    with Session(engine) as sess:
        before = passing.mark(sess, course)
    after = passing.GRADUATE if graduate else passing.UNDERGRADUATE
    link = (f"/courses/{course.id}/overview", SEE, False)
    if before == after:
        return turn(i18n.translate(NOTHING, lang, mark=f"{after:g}"), f"The passing grade was already {after:g}.", link=link)
    card = {"before": before, "after": after, "graduate": graduate, "saved": False}
    card["approval"] = _seal(course.id, professor.id, chat_job, card)
    program = i18n.translate(GRADUATE if graduate else UNDERGRADUATE, lang)
    text = "\n\n".join((i18n.translate(TITLE, lang, before=f"{before:g}", after=f"{after:g}", program=program),
                        i18n.translate(EFFECT, lang)))
    return turn(text, f"{_PENDING} {before:g} to {after:g}.", passing=card, link=link)


def apply(sess, professor, course, card: dict) -> str:
    """Save an approved card. "" when saved, else the refusal (English). The caller commits."""
    if passing.mark(sess, course) != card["before"]:
        return CHANGED
    save(sess, professor, course, card["graduate"], via="course_assistant")
    return ""


def save(sess, professor, course, graduate: bool, *, via: str) -> None:
    """The professor's choice and its line in History, from the chat or from Overview."""
    from musai.audit import log as audit_log

    before = passing.mark(sess, course)
    passing.choose(sess, course.id, graduate)
    after = passing.GRADUATE if graduate else passing.UNDERGRADUATE
    if before != after:
        audit_log(sess, "passing_grade_saved", actor=professor.email, target=f"course:{course.id}", env=course.moodle_env,
                  dry_run=False, detail={"grade": f"{after:g}", "before": f"{before:g}", "via": via})


def settle(job_id: int, *, owner: str) -> None:
    """Mark the card saved and say so in the turn's memory."""
    from musai import jobs

    result = (jobs.get(job_id, owner=owner) or {}).get("result") or {}
    if card := result.get("passing"):
        memo = str((result.get("proposal") or {}).get("memo") or "").replace(_PENDING, _SETTLED, 1)
        jobs.update(job_id, result={"passing": {**card, "saved": True}, "proposal": {**(result.get("proposal") or {}), "memo": memo}})
