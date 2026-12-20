"""Sending a period's grades to SEGA from the Course Assistant chat (task 23, step 5B).

5B-1, this file today: "send Parcial 2 to SEGA" shows what would go to SEGA, and the card's button
runs the existing read-only SEGA dry run with the professor's own SEGA login. Nothing is written to
SEGA here. The save (5B-2) comes next, with a second confirmation, through `sega_writer` (save,
never confirm).

The card is sealed to its chat turn and to the grades it lists; a check refuses grades that changed
since, before SEGA opens.
"""
from __future__ import annotations

import hmac
import json

from musai.assistant import course_mapping
from musai.db import engine

CHECK_KIND = "sega_check"
SHOWN = 12

GONE = course_mapping.GONE
NOT_ACTIVE = "SEGA only takes grades for a course in the active semester."
NO_GROUP = "This course has no SEGA group yet."
NO_EVALUATION = "{period} has no SEGA evaluation."
RECOMPUTE = "Recompute {period} with the current weights and activities first."
NO_LOGIN = "Save your SEGA login in Settings first."
CHANGED = "The grades changed since this review. Ask again in the chat."
BUSY = "A SEGA check is already running for this course."
FAILED = "The SEGA check could not finish. Nothing was written to SEGA."

#: Refusals raised by `sega.dry_run_for_course`, shown translated when the check stops on one.
CHECK_ERRORS = (
    "This grading period is not part of the course.", NOT_ACTIVE, "Recompute the period before checking SEGA.",
    "The grades changed since the review. Ask again in the chat.", "Save your SEGA login in Settings and try again.",
)

WORDS = (
    NOT_ACTIVE, NO_GROUP, NO_EVALUATION, RECOMPUTE, NO_LOGIN, CHANGED, BUSY, FAILED, *CHECK_ERRORS,
    "**{period} → SEGA** · group {group}, {evaluation}.", "{count} grades would go to SEGA:",
    "1 grade would go to SEGA:", "- {name}: **{grade}**", "- and {count} more",
    "Nothing is sent yet. First, MUS+AI reads SEGA and compares it with these grades (read-only).",
    "Before this can go to SEGA:", "- {problem}", "Reading SEGA (read-only)…",
)


def _seal(course_id: int, professor_id: int, chat_job: int, card: dict) -> str:
    from musai.config import settings

    body = json.dumps([course_id, professor_id, chat_job, card["period"], card["group"], card["evaluation"],
                       sorted(card["values"].items())], sort_keys=True).encode()
    return hmac.digest(settings.session_secret.encode(), b"sega-review:" + body, "sha256").hex()


def check(card: dict, course, professor, chat_job: int) -> bool:
    try:
        expected = _seal(course.id, professor.id, chat_job, card)
    except (KeyError, TypeError, AttributeError):
        return False
    return bool(card.get("approval")) and hmac.compare_digest(str(card["approval"]).encode(), expected.encode())


def review(sess, professor, course, partial) -> dict:
    """What would go to SEGA for one period, and what stops it. Reads only MUS+AI."""
    from musai.automation import credentials, sega
    from musai.semesters import active_semester
    from musai.sega_periods import PERIODS, evaluation_label

    problems: list[tuple[str, dict]] = []
    semester = active_semester(sess)
    if semester is None or course.semester_id != semester.id:
        problems.append((NOT_ACTIVE, {}))
    evaluation = evaluation_label(partial.sega_evaluacion)
    if evaluation not in PERIODS:
        problems.append((NO_EVALUATION, {"period": partial.name}))
    values, names, group = {}, {}, ""
    try:
        plan = sega.dry_run_plan(sess, course, partial)
        values, names, group = plan["computed"], plan["names"], plan["sega_group"]
    except RuntimeError:
        problems.append((RECOMPUTE, {"period": partial.name}))
    from musai.mapping import sega_group_code

    group = group or sega_group_code(course.sega_group_label or course.group_code)
    if not group:
        problems.append((NO_GROUP, {}))
    if (not values or set(values) != set(names)) and (RECOMPUTE, {"period": partial.name}) not in problems:
        problems.append((RECOMPUTE, {"period": partial.name}))
    try:
        credentials.resolve_for_professor(professor, system="sega")
    except credentials.CredentialsMissing:
        problems.append((NO_LOGIN, {}))
    return {"period": partial.id, "period_name": partial.name, "group": group, "evaluation": evaluation,
            "values": values, "names": names, "problems": problems}


def describe(found: dict, lang: str) -> str:
    from musai import i18n

    def t(text, **params):
        return i18n.translate(text, lang, **params)

    lines = [t("**{period} → SEGA** · group {group}, {evaluation}.", period=found["period_name"],
               group=found["group"] or "—", evaluation=found["evaluation"] or "—"), ""]
    if found["problems"]:
        lines.append(t("Before this can go to SEGA:"))
        lines += [t("- {problem}", problem=t(text, **params)) for text, params in found["problems"]]
        return "\n".join(lines)
    count = len(found["values"])
    lines.append(t("1 grade would go to SEGA:") if count == 1 else t("{count} grades would go to SEGA:", count=count))
    ordered = sorted(found["values"], key=lambda mat: found["names"].get(mat, mat))
    lines += [t("- {name}: **{grade}**", name=found["names"].get(mat, mat), grade=f"{found['values'][mat]:.1f}")
              for mat in ordered[:SHOWN]]
    if count > SHOWN:
        lines.append(t("- and {count} more", count=count - SHOWN))
    lines += ["", t("Nothing is sent yet. First, MUS+AI reads SEGA and compares it with these grades (read-only).")]
    return "\n".join(lines)


def propose(*, professor, course, partial, prompt: str, lang: str, chat_job: int) -> dict:
    """A SEGA review card for one period. Nothing is read from or written to SEGA here."""
    from sqlmodel import Session

    from musai.assistant.course_gradebook import turn as _turn

    with Session(engine, expire_on_commit=False) as sess:
        found = review(sess, professor, course, partial)
    text = describe(found, lang)
    memo = f"Reviewed {partial.name} for SEGA, nothing sent: " + prompt
    if found["problems"]:
        return {**_turn(text, memo, lang), "route": "partials"}
    card = {key: found[key] for key in ("period", "period_name", "group", "evaluation", "values")}
    card |= {"count": len(card["values"]), "check": None}
    card["approval"] = _seal(course.id, professor.id, chat_job, card)
    return {**_turn(text, memo, lang, sega=card), "route": "partials"}


def start_check(professor, course, chat_job: int, card: dict) -> tuple[int | None, str, dict]:
    """Start the read-only SEGA check for a sealed card: `(job id, "", {})` or `(None, refusal, params)`."""
    from sqlmodel import Session

    from musai import jobs
    from musai.models import Partial

    with Session(engine, expire_on_commit=False) as sess:
        partial = sess.get(Partial, card["period"])
        if partial is None or partial.course_id != course.id:
            return None, GONE, {}
        found = review(sess, professor, course, partial)
    if found["problems"]:
        text, params = found["problems"][0]
        return None, text, params
    if found["values"] != card["values"] or found["group"] != card["group"]:
        return None, CHANGED, {}
    if jobs.running_for(professor.email, CHECK_KIND, target=str(course.id)):
        return None, BUSY, {}
    values, professor_id, course_id, period = dict(card["values"]), professor.id, course.id, card["period"]
    check_id = jobs.start(CHECK_KIND, owner=professor.email,
                          params={"target": str(course.id), "period": period, "chat_job": chat_job},
                          work=lambda job_id: _check_work(job_id, professor_id, course_id, period, values))
    return check_id, "", {}


def _check_work(job_id: int, professor_id: int, course_id: int, period: int, values: dict) -> dict:
    from sqlmodel import Session

    from musai import jobs
    from musai.automation import credentials, sega
    from musai.models import Professor

    jobs.update(job_id, step="Reading SEGA (read-only)…")
    with Session(engine, expire_on_commit=False) as sess:
        professor = sess.get(Professor, professor_id)
    try:
        identity = credentials.resolve_for_professor(professor, system="sega")
    except credentials.CredentialsMissing:
        return {"ok": False, "error": NO_LOGIN}
    try:
        diff = sega.dry_run_for_course(course_id, period, user=identity.username, password=identity.password,
                                       expected=values)
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc) if str(exc) in CHECK_ERRORS else FAILED}
    except Exception as exc:  # a browser or network failure: read-only, so say so and stop
        import logging

        logging.getLogger(__name__).warning("SEGA check %s failed (%s)", job_id, type(exc).__name__)
        return {"ok": False, "error": FAILED}
    return {"ok": True, "diff": diff, "ready": bool(diff.get("complete")) and not diff.get("differs")}
