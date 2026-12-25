"""Sending a period's grades to SEGA from the Course Assistant chat (task 23, step 5B).

5B-1: "send Parcial 2 to SEGA" shows what would go to SEGA, and the card's button runs the existing
read-only SEGA dry run with the professor's own SEGA login (it also reads the evaluation's date).
5B-2: when that check found no conflict, the second confirmation is typing "SAVE {group}
{evaluation}"; `sega_writer.save_from_chat` then clicks Guardar once (never Confirmar), never
overwrites a different grade, and verifies with a fresh read.

The evaluation date (decided December 19, 2026): a date the professor asked for wins; otherwise SEGA's
current date stays, and when SEGA has none, today's date is written. The form shows the date before
the second confirmation.

A special period (Extraordinario, Título de Suficiencia; December 21, 2026) sends only the students registered
for it, as the latest checked registration list has them, each with their exam grade. Every registered student
needs a grade, and the check also refuses a registered student SEGA doesn't list (an ordinary period treats that
as a deactivated student and skips them).

The card is sealed to its chat turn, the grades, the group, the evaluation and any date asked for; the
check and the save refuse anything that changed since, before SEGA opens and again before saving.
"""
from __future__ import annotations

import hmac
import json
import re
from datetime import date as _date, datetime

from musai.assistant import course_mapping
from musai.db import engine

CHECK_KIND = "sega_check"
SAVE_KIND = "sega_save"
SHOWN = 12

GONE = course_mapping.GONE
NOT_ACTIVE = "SEGA only takes grades for a course in the active semester."
NO_GROUP = "This course has no SEGA group yet."
TEST_COURSE = "Grades from this Moodle space don't go to SEGA."
NO_EVALUATION = "{period} has no SEGA evaluation."
RECOMPUTE = "Recompute {period} with the current marks, weights and activities first."
NO_LOGIN = "Save your SEGA login in Settings first."
CHANGED = "The grades changed since this review. Ask again in the chat."
BUSY = "A SEGA check is already running for this course."
FAILED = "The SEGA check could not finish. Nothing was written to SEGA."
TARGET_CHANGED = "This period's SEGA group or evaluation changed since the review. Ask again in the chat."
BAD_DATE = "Say the evaluation date as day, month and year."
NOT_LISTED = "SEGA doesn't list every registered student for this exam. Check the registrations on the Special Exams page."
# 5B-2, the save
NOT_CHECKED = "Check against SEGA first. Saving needs a check that found no conflicts."
CONFIRM = "Type {phrase} exactly to save."
NO_DATE = "MUS+AI could not read the evaluation date in SEGA, so it can't save from the chat."
DATE_MOVED = "The date to write changed since this form was shown. Reload the chat and try again."
RECHECK = "The grades changed since the SEGA check. Ask again in the chat."
SAVE_BUSY = "A SEGA save is already running for this course."
REFUSED = "MUS+AI stopped before saving. Nothing was written to SEGA."
SAVE_FAILED = "The SEGA save could not start. Nothing was written to SEGA."
SAVING = "Saving in SEGA (Guardar only, never Confirmar)…"

#: Refusals raised by `sega.dry_run_for_course`, shown translated when the check stops on one.
CHECK_ERRORS = (
    "This grading period is not part of the course.", NOT_ACTIVE, "Recompute the period before checking SEGA.",
    "The grades changed since the review. Ask again in the chat.", "Save your SEGA login in Settings and try again.",
    TARGET_CHANGED,
)

WORDS = (
    TEST_COURSE, NOT_ACTIVE, NO_GROUP, NO_EVALUATION, RECOMPUTE, NO_LOGIN, CHANGED, BUSY, FAILED, BAD_DATE, *CHECK_ERRORS,
    NOT_LISTED, "- {name}", "1 registered student's exam grade would go to SEGA:",
    "{count} registered students' exam grades would go to SEGA:",
    NOT_CHECKED, CONFIRM, NO_DATE, DATE_MOVED, RECHECK, SAVE_BUSY, REFUSED, SAVE_FAILED, SAVING,
    "**{period} → SEGA** · group {group}, {evaluation}.", "{count} grades would go to SEGA:",
    "1 grade would go to SEGA:", "- {name}: **{grade}**", "- and {count} more",
    "Nothing is sent yet. First, MUS+AI reads SEGA and compares it with these grades (read-only).",
    "Before this can go to SEGA:", "Reading SEGA (read-only)…",
    "Evaluation date: **{date}**, as you asked.",
    "Evaluation date: the one SEGA already has, or today's date if it has none.",
)


def today() -> str:
    """The professor's date in SEGA's format, DD/MM/YYYY (UACH's time zone)."""
    from zoneinfo import ZoneInfo

    from musai.config import settings

    return datetime.now(ZoneInfo(settings.timezone)).strftime("%d/%m/%Y")


def today_iso() -> str:
    return datetime.strptime(today(), "%d/%m/%Y").date().isoformat()


def sega_date(text: str) -> str | None:
    """A date as the chat gave it (YYYY-MM-DD, or DD/MM/YYYY) in SEGA's DD/MM/YYYY; "" for none, None if invalid."""
    text = (text or "").strip()
    if not text:
        return ""
    for pattern in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            parsed = datetime.strptime(text, pattern).date()
        except ValueError:
            continue
        return parsed.strftime("%d/%m/%Y") if _date(2000, 1, 1) <= parsed <= _date(2099, 12, 31) else None
    return None


def phrase(card: dict, lang: str = "en") -> str:
    """The second confirmation the professor types."""
    return f"{'GUARDAR' if lang == 'es' else 'SAVE'} {card['group']} {card['evaluation']}"


def typed_ok(card: dict, typed: str) -> bool:
    said = re.sub(r"\s+", " ", (typed or "").strip().upper())
    return said in {phrase(card, "en"), phrase(card, "es")}


def date_plan(card: dict, check_result: dict) -> dict | None:
    """The date the save writes or keeps: `{date, current, keep}`, or None when SEGA's date couldn't be read."""
    current = check_result.get("date")
    if current is None or not isinstance(current, str):
        return None
    wanted = card.get("date") or current or today()
    return {"date": wanted, "current": current, "keep": wanted == current}


def _seal(course_id: int, professor_id: int, chat_job: int, card: dict) -> str:
    from musai.config import settings

    sealed = [course_id, professor_id, chat_job, card["period"], card["group"], card["evaluation"],
              sorted(card["values"].items())]
    if card.get("date"):
        sealed.append(card["date"])
    body = json.dumps(sealed, sort_keys=True).encode()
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
    if course.catalog_only:  # a Capacitación (test) course's grades never go to SEGA
        problems.append((TEST_COURSE, {}))
    evaluation = evaluation_label(partial.sega_evaluacion)
    if evaluation not in PERIODS:
        problems.append((NO_EVALUATION, {"period": partial.name}))
    from musai.sega_periods import is_special_period

    special = is_special_period(partial.sega_evaluacion)
    values, names, group, missing = {}, {}, "", []
    try:
        plan = sega.period_plan(sess, course, partial)
        values, names, group = plan["computed"], plan["names"], plan["sega_group"]
    except sega.SpecialNotReady as exc:
        problems.append((exc.template, exc.params))
        missing = exc.missing
    except RuntimeError:
        problems.append((RECOMPUTE, {"period": partial.name}))
    empty = []
    if not special:
        from musai.grading import empty_marks, freshness

        empty = empty_marks.find(sess, partial)
        gaps = freshness.gaps(sess, partial)
        problems += gaps + ([(freshness.FIX, {"period": partial.name})] if gaps else [])
    from musai.mapping import sega_group_of

    group = group or sega_group_of(course)
    if not group:
        problems.append((NO_GROUP, {}))
    if (not special and (not values or set(values) != set(names))
            and (RECOMPUTE, {"period": partial.name}) not in problems):
        problems.append((RECOMPUTE, {"period": partial.name}))
    try:
        credentials.resolve_for_professor(professor, system="sega")
    except credentials.CredentialsMissing:
        problems.append((NO_LOGIN, {}))
    return {"period": partial.id, "period_name": partial.name, "group": group, "evaluation": evaluation,
            "values": values, "names": names, "problems": problems, "special": special, "missing": missing,
            "empty": empty}


def describe(found: dict, lang: str, *, date: str = "") -> str:
    from musai import i18n
    from musai.grading import freshness

    def t(text, **params):
        return i18n.translate(text, lang, **params)

    lines = [t("**{period} → SEGA** · group {group}, {evaluation}.", period=found["period_name"],
               group=found["group"] or "—", evaluation=found["evaluation"] or "—"), ""]
    if found["problems"]:
        lines.append(t("Before this can go to SEGA:"))
        lines += [f"- {freshness.say(problem, lang)}" for problem in found["problems"]]
        missing = found.get("missing") or []
        lines += [t("- {name}", name=name) for name in missing[:SHOWN]]
        if len(missing) > SHOWN:
            lines.append(t("- and {count} more", count=len(missing) - SHOWN))
        return "\n".join(lines)
    count = len(found["values"])
    if found.get("special"):
        lines.append(t("1 registered student's exam grade would go to SEGA:") if count == 1 else
                     t("{count} registered students' exam grades would go to SEGA:", count=count))
    else:
        lines.append(t("1 grade would go to SEGA:") if count == 1 else
                     t("{count} grades would go to SEGA:", count=count))
    ordered = sorted(found["values"], key=lambda mat: found["names"].get(mat, mat))
    lines += [t("- {name}: **{grade}**", name=found["names"].get(mat, mat), grade=f"{found['values'][mat]:.1f}")
              for mat in ordered[:SHOWN]]
    if count > SHOWN:
        lines.append(t("- and {count} more", count=count - SHOWN))
    if found.get("empty"):
        from musai.grading import empty_marks

        lines += ["", *empty_marks.lines(found["empty"], found["period_name"], lang)]
    lines += ["", t("Evaluation date: **{date}**, as you asked.", date=date) if date else
              t("Evaluation date: the one SEGA already has, or today's date if it has none."),
              "", t("Nothing is sent yet. First, MUS+AI reads SEGA and compares it with these grades (read-only).")]
    return "\n".join(lines)


def propose(*, professor, course, partial, prompt: str, lang: str, chat_job: int, date: str = "") -> dict:
    """A SEGA review card for one period. Nothing is read from or written to SEGA here.

    `date` is the evaluation date the professor asked for, as the chat read it ("" for none).
    """
    from sqlmodel import Session

    from musai.assistant.course_gradebook import turn as _turn

    with Session(engine, expire_on_commit=False) as sess:
        found = review(sess, professor, course, partial)
    wanted = sega_date(date)
    if wanted is None:
        found["problems"].append((BAD_DATE, {}))
        wanted = ""
    text = describe(found, lang, date=wanted)
    memo = f"Reviewed {partial.name} for SEGA, nothing sent: " + prompt
    if found["problems"]:
        return {**_turn(text, memo, lang), "route": "partials"}
    card = {key: found[key] for key in ("period", "period_name", "group", "evaluation", "values")}
    card |= {"count": len(card["values"]), "check": None, **({"date": wanted} if wanted else {})}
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
    if found["group"] != card["group"] or found["evaluation"] != card["evaluation"]:
        return None, TARGET_CHANGED, {}
    if found["values"] != card["values"]:
        return None, CHANGED, {}
    if jobs.running_for(professor.email, CHECK_KIND, target=str(course.id)) or jobs.running_for(
            professor.email, SAVE_KIND, target=str(course.id)):
        return None, BUSY, {}
    values, professor_id, course_id, period = dict(card["values"]), professor.id, course.id, card["period"]
    target = (card["group"], card["evaluation"])
    check_id = jobs.start(CHECK_KIND, owner=professor.email,
                          params={"target": str(course.id), "period": period, "chat_job": chat_job},
                          work=lambda job_id: _check_work(job_id, professor_id, course_id, period, values, target))
    return check_id, "", {}


def _check_work(job_id: int, professor_id: int, course_id: int, period: int, values: dict,
                target: tuple[str, str]) -> dict:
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
                                       expected=values, group=target[0], evaluation=target[1])
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc) if str(exc) in CHECK_ERRORS else FAILED}
    except Exception as exc:  # a browser or network failure: read-only, so say so and stop
        import logging

        logging.getLogger(__name__).warning("SEGA check %s failed (%s)", job_id, type(exc).__name__)
        return {"ok": False, "error": FAILED}
    date, closed = diff.pop("date", None), diff.pop("closed", None)
    from musai.sega_periods import is_special_period

    # A registered student SEGA doesn't list is not a deactivated student to skip: the registrations are stale.
    unlisted = is_special_period(target[1]) and bool(diff.get("missing_in_sega"))
    return {"ok": True, "diff": diff, "date": date, "closed": closed is not None, "notice": closed or "",
            **({"error": NOT_LISTED} if unlisted else {}),
            "ready": bool(diff.get("complete")) and not diff.get("differs") and closed is None and not unlisted}


# ── 5B-2: the save ────────────────────────────────────────────────────────────

def save_form(card: dict, check: dict | None, lang: str) -> dict | None:
    """What the save form shows under a check that found no conflict, or None when there is nothing to offer.

    `{"phrase", "plan"}`; `plan` is None when SEGA's date couldn't be read (the form says so and offers nothing).
    """
    if not check or check.get("kind") != CHECK_KIND or check.get("status") != "done" or card.get("save"):
        return None
    result = check.get("result") or {}
    if not (result.get("ok") and result.get("ready")):
        return None
    return {"phrase": phrase(card, lang), "plan": date_plan(card, result)}


def start_save(professor, course, chat_job: int, card: dict, *, typed: str, shown_date: str, lang: str = "en"
               ) -> tuple[int | None, str, dict]:
    """The second confirmation: start the save job, or `(None, refusal, params)`. Nothing opens SEGA here."""
    from sqlmodel import Session

    from musai import jobs
    from musai.automation import sega_writer
    from musai.models import Partial

    check = jobs.get(card["check"], owner=professor.email) if card.get("check") else None
    result = (check or {}).get("result") or {}
    if not check or check["kind"] != CHECK_KIND or check["status"] != "done" or not (
            result.get("ok") and result.get("ready")):
        return None, NOT_CHECKED, {}
    if not typed_ok(card, typed):
        return None, CONFIRM, {"phrase": phrase(card, lang)}
    plan = date_plan(card, result)
    if plan is None:
        return None, NO_DATE, {}
    if (shown_date or "").strip() != plan["date"]:
        return None, DATE_MOVED, {}
    with Session(engine, expire_on_commit=False) as sess:
        partial = sess.get(Partial, card["period"])
        if partial is None or partial.course_id != course.id:
            return None, GONE, {}
        found = review(sess, professor, course, partial)
        if found["problems"]:
            text, params = found["problems"][0]
            return None, text, params
        if found["group"] != card["group"] or found["evaluation"] != card["evaluation"]:
            return None, TARGET_CHANGED, {}
        if found["values"] != card["values"]:
            return None, CHANGED, {}
        try:
            sega_writer.chat_operation(sess, course, card["period"], date=plan["date"])
        except sega_writer.SaveRefused:
            return None, RECHECK, {}
    if jobs.running_for(professor.email, SAVE_KIND, target=str(course.id)) or jobs.running_for(
            professor.email, CHECK_KIND, target=str(course.id)):
        return None, SAVE_BUSY, {}
    values, professor_id, course_id, period = dict(card["values"]), professor.id, course.id, card["period"]
    target = (card["group"], card["evaluation"])
    save_id = jobs.start(SAVE_KIND, owner=professor.email,
                         params={"target": str(course.id), "period": period, "chat_job": chat_job,
                                 "date": plan["date"], "keep_date": plan["keep"]},
                         work=lambda job_id: _save_work(job_id, professor_id, course_id, period, values, target, plan))
    return save_id, "", {}


def _same(operation: dict, values: dict, target: tuple[str, str]) -> bool:
    return operation["planned"] == values and (operation["sega_group"], operation["evaluacion"]) == target


def _save_work(job_id: int, professor_id: int, course_id: int, period: int, values: dict,
               target: tuple[str, str], plan: dict) -> dict:
    import logging

    from sqlmodel import Session

    from musai import jobs
    from musai.automation import credentials, sega_writer
    from musai.models import Course, Professor

    jobs.update(job_id, step=SAVING)
    shown = {"date": plan["date"], "current": plan["current"], "keep": plan["keep"]}

    def load():
        with Session(engine, expire_on_commit=False) as sess:
            course = sess.get(Course, course_id)
            if course is None or course.professor_id != professor_id:
                raise sega_writer.SaveRefused("The course changed.")
            operation = sega_writer.chat_operation(sess, course, period, date=plan["date"])
        if not _same(operation, values, target):
            raise sega_writer.SaveRefused("The grades changed since the review.")
        return operation

    with Session(engine, expire_on_commit=False) as sess:
        professor = sess.get(Professor, professor_id)
    try:
        identity = credentials.resolve_for_professor(professor, system="sega")
    except credentials.CredentialsMissing:
        return {"ok": False, "error": NO_LOGIN, "plan": shown}
    try:
        operation = load()

        def before_save():  # just before the one click: the grades must still be the reviewed ones
            if load() != operation:
                raise sega_writer.SaveRefused("The grades changed before saving.")

        outcome = sega_writer.save_from_chat(operation, identity=identity, actor=professor.email,
                                             keep_date=plan["keep"], current_date=plan["current"],
                                             before_save=before_save)
    except sega_writer.SavePaused as exc:
        return {"ok": False, "error": exc.MESSAGE, "plan": shown}
    except sega_writer.SaveRefused as exc:  # raised before the click: nothing was written
        return {"ok": False, "error": REFUSED, "detail": str(exc)[:300], "plan": shown}
    except Exception as exc:  # the writer re-raises only failures before the click
        logging.getLogger(__name__).warning("SEGA save %s failed (%s)", job_id, type(exc).__name__)
        return {"ok": False, "error": SAVE_FAILED, "plan": shown}
    verification = outcome.get("verification") or {}
    return {"ok": outcome.get("outcome") == "saved", "outcome": outcome.get("outcome"), "plan": shown,
            "save_attempted": bool(outcome.get("save_attempted")),
            "skipped": int(outcome.get("skipped_deactivated") or 0),
            "verified": int(verification.get("matches") or 0), "total": int(verification.get("total") or 0),
            "date_matches": outcome.get("date_matches"), "date_preserved": outcome.get("date_preserved")}
