"""Missing work counted as 0 in Moodle too, for one grading period, through the chat (December 25, 2026).

"Que en Moodle cuente como cero lo que no entregaron en el parcial 1": MUS+AI's own grade, the one that goes to SEGA,
already counts an empty mark as 0. Moodle leaves it out, so students can see a higher average there. The card says which
gradebook categories change and whose marks are empty; Approve turns Moodle's switch in each one (`empty_in_moodle`) and
reads it back. The way back is the same card. `course_partials` reads the request: this adds no AI call.
"""
from __future__ import annotations

import hmac
import json

from musai.assistant.course_gradebook import turn as _turn
from musai.db import engine
from musai.grading import empty_in_moodle, empty_marks

KIND = "missing_work"
COUNT, LEAVE = "moodle_zeros", "moodle_blanks"
MAX_CATEGORIES = 20

GONE = "This proposal is no longer available. Ask the Course Assistant again."
NO_ACTIVITIES = "MUS+AI has no Moodle activities in {period} yet. Ask me to update the Gradebook first."
NO_CATEGORY = ("Moodle's gradebook in this course has no category with only {period}'s activities, so counting missing work as 0 "
               "there would also touch other periods or make-up exams. MUS+AI's {period} already counts it as 0, and that is the "
               "grade that goes to SEGA.")
ALREADY = "Moodle already counts missing work as 0 in {period}."
ALREADY_OUT = "Moodle already leaves missing work out of the average in {period}."
TITLE = "**{period}** · count missing work as 0 in Moodle too."
TITLE_OUT = "**{period}** · leave missing work out of Moodle's average again."
WHERE = "In Moodle's gradebook: {names}."
EFFECT = ("Students will see their average with a 0 for each quiz, forum or homework they didn't do. No mark is written on "
          "anyone: late work can still be graded, and you can ask me to undo it.")
EARLY = "Work they still have time to do counts as 0 too, so do this when {period} is over."
COLUMNS = "It also counts the empty marks of: {names}."
EFFECT_OUT = "Moodle's average will only count marked work. MUS+AI's {period} and SEGA stay as they are."
READING, SAVING = "Reading Moodle's gradebook…", "Changing Moodle's gradebook…"
NO_ANSWER = "Moodle did not respond. Check it in Moodle."
WORDS = (GONE, NO_ACTIVITIES, NO_CATEGORY, ALREADY, ALREADY_OUT, TITLE, TITLE_OUT, WHERE, EFFECT, EARLY, COLUMNS, EFFECT_OUT,
         READING, SAVING, NO_ANSWER)
_PENDING, _SETTLED = "Proposed for Moodle's gradebook, not saved:", "Sent to Moodle's gradebook:"


def _seal(course_id: int, professor_id: int, chat_job: int, card: dict) -> str:
    from musai.config import settings

    body = json.dumps([course_id, professor_id, chat_job, card["moodle"], card["period"], card["count"], card["categories"]],
                      sort_keys=True).encode()
    return hmac.digest(settings.session_secret.encode(), b"missing-work-review:" + body, "sha256").hex()


def check(card: dict, course, professor, chat_job: int) -> bool:
    """The card is the one this chat turn proposed, unchanged, for the same Moodle course."""
    from musai.moodle_spaces import course_host

    try:
        expected = _seal(course.id, professor.id, chat_job, card)
    except (KeyError, TypeError):
        return False
    return (bool(card.get("approval")) and hmac.compare_digest(str(card["approval"]).encode(), expected.encode())
            and card["moodle"] == [course_host(course), str(course.moodle_course_id)])


def propose(*, professor, course, partial, prompt: str, lang: str, chat_job: int, count: bool,
            on_step=lambda message: None) -> dict:
    """The card for one period, or why Moodle can't do it for that period alone. Reads Moodle, changes nothing."""
    from sqlmodel import Session, select

    from musai import i18n
    from musai.automation.credentials import resolve_for_professor
    from musai.coursebuild import content_moodle
    from musai.models import Activity
    from musai.moodle_spaces import course_host

    def t(text, **params):
        return i18n.translate(text, lang, **params)

    def turn(text, memo, **extra):
        return {**_turn(text, memo, lang, **extra), "route": "partials"}

    with Session(engine) as sess:
        mine = {str(cmid) for cmid in sess.exec(select(Activity.moodle_cmid).where(
            Activity.course_id == course.id, Activity.partial_id == partial.id)) if cmid}
        empty = empty_marks.find(sess, partial) if count else []
    if not mine:
        return turn(t(NO_ACTIVITIES, period=partial.name), "Said the period has no Moodle activities: " + prompt)
    on_step(READING)
    host = course_host(course)
    with content_moodle.connect(int(course.moodle_course_id), resolve_for_professor(professor), host=host) as site:
        found, columns = empty_in_moodle.belonging(empty_in_moodle.tree(site), mine)
        if not found or len(found) > MAX_CATEGORIES:
            return turn(t(NO_CATEGORY, period=partial.name), f"Said Moodle has no category for {partial.name} alone.")
        change = [item for item in found if empty_in_moodle.counted(site, item["id"]) != count]
    if not change:
        return turn(t(ALREADY if count else ALREADY_OUT, period=partial.name), "Nothing to change in Moodle's gradebook.")
    card = {"moodle": [host, str(course.moodle_course_id)], "period": partial.id, "period_name": partial.name, "count": count,
            "categories": [{"id": item["id"], "name": item["name"]} for item in change], "job": None}
    card["approval"] = _seal(course.id, professor.id, chat_job, card)
    names = ", ".join(f"“{item['name']}”" for item in change)
    lines = [t(TITLE if count else TITLE_OUT, period=partial.name), t(WHERE, names=names)]
    if count:
        lines += [t(EFFECT), t(EARLY, period=partial.name), *([t(COLUMNS, names=", ".join(columns[:6]))] if columns else []),
                  "\n".join(empty_marks.lines(empty, partial.name, lang, moodle=False))]
    else:
        lines.append(t(EFFECT_OUT, period=partial.name))
    memo = f"{'count' if count else 'leave out'} missing work, {partial.name}"
    return turn("\n\n".join(line for line in lines if line), f"{_PENDING} {memo}", **{KIND: card})


def start(professor, course, chat_job: int, card: dict) -> tuple[int | None, str]:
    """Start the Moodle job of an approved card: `(job, refusal)`."""
    from musai import jobs

    if card.get("job") or not check(card, course, professor, chat_job):
        return None, GONE
    if jobs.course_busy(course.id):
        return None, jobs.COURSE_BUSY
    professor_id, course_id = professor.id, course.id
    job = jobs.start(KIND, owner=professor.email, params={"target": course.id, "via": "course_assistant"}, writes=course.id,
                     work=lambda job_id: save(job_id, professor_id, course_id, card))
    result = (jobs.get(chat_job, owner=professor.email) or {}).get("result") or {}
    memo = str((result.get("proposal") or {}).get("memo") or "").replace(_PENDING, _SETTLED, 1)
    jobs.update(chat_job, result={KIND: {**card, "job": job}, "proposal": {**(result.get("proposal") or {}), "memo": memo}})
    return job, ""


def save(job_id: int, professor_id: int, course_id: int, card: dict) -> dict:
    """Turn the switch in each category, one by one. It stops at the first that Moodle doesn't confirm."""
    from sqlmodel import Session

    from musai import jobs
    from musai.audit import log as audit_log
    from musai.automation._log import logger
    from musai.automation.credentials import CredentialsMissing, resolve_for_professor
    from musai.automation.moodle_direct import MoodleSourceError
    from musai.coursebuild import content_moodle
    from musai.models import Course, Professor
    from musai.moodle_spaces import course_host

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = sess.get(Professor, professor_id), sess.get(Course, course_id)
    if not professor or not course or [course_host(course), str(course.moodle_course_id)] != card["moodle"]:
        return {"ok": False, "error": GONE}
    rows, saved, failures = card["categories"], [], []

    def record(action: str, **detail):
        with Session(engine) as sess:
            audit_log(sess, action, actor=professor.email, env=course.moodle_env, dry_run=False, target=f"course:{course.id}",
                      detail={"job": job_id, "host": card["moodle"][0], "period": card["period_name"], "count": card["count"], **detail})
            sess.commit()

    jobs.update(job_id, step=SAVING, result={"total": len(rows), "saved": 0})
    record("missing_work_started", categories=rows)
    try:
        with content_moodle.connect(int(card["moodle"][1]), resolve_for_professor(professor), host=card["moodle"][0]) as site:
            for row in rows:
                try:
                    empty_in_moodle.write(site, row["id"], count=card["count"])
                except Exception as exc:
                    logger.warning(f"missing work: {type(exc).__name__}")
                    failures.append({"name": row["name"], "error": str(exc) if isinstance(exc, MoodleSourceError) else NO_ANSWER})
                    break
                saved.append(row["name"])
                jobs.update(job_id, result={"saved": len(saved)})
    except (MoodleSourceError, CredentialsMissing) as exc:
        failures = failures or [{"name": "", "error": str(exc)}]
    record("missing_work_written", ok=len(saved) == len(rows), saved=saved)
    return {"ok": len(saved) == len(rows), "total": len(rows), "saved": len(saved), "failures": failures}
