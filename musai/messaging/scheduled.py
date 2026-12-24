"""A message to students, approved today and sent later: "when Partial 2 opens, tell everyone".

The owner's decisions (December 23, 2026):

- One card with the exact text, who gets it and when; one confirmation schedules it. The Scheduled tab shows it
  and cancels it.
- On its day it goes out without asking. After that day MUS+AI asks first, and after a week it isn't sent.
- A message that says something is open is sent only after Moodle shows it open. The students who are missing an
  activity are read then, not when the message was approved.

🔴 Everything here that is in doubt stops the message and says why (`needs_review`). Only the Messages page's own
sender (`messaging.jobs.start_selected`, with its roster, repeat and course checks) reaches students.

States: `waiting` (for the date change it follows), `scheduled`, `sending`, `sent`, `skipped` (nobody left to
remind), `needs_review`, `missed`, `cancelled`.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import update
from sqlmodel import Session, select

from musai import audit, jobs
from musai.coursedates.late_windows import _local, _utc
from musai.db import engine
from musai.models import Course, JobRequest, Professor, ScheduledMessage
from musai.moodle_spaces import course_host

LOG = logging.getLogger(__name__)

MESSAGE = "message"
#: After a check that couldn't finish (Moodle down, a date change running), the next one waits this long.
RETRY, SOON = timedelta(minutes=30), timedelta(minutes=2)
#: A message later than this is not sent any more, not even by asking.
KEEP = timedelta(days=7)
#: Nobody asked for an hour: students are not written to at night.
MORNING, EVENING, NIGHT = 8, 20, 21
#: Moodle needs its own moment to open an activity.
AFTER_OPENING = timedelta(minutes=5)
MAX_AHEAD = timedelta(days=366)

PAST = "That time has already passed. Say a later one."
TOO_FAR = "Schedule a message at most one year ahead."
CLOSED = "It wasn't sent: Moodle doesn't show these open to students: {names}."
NOTHING_OPEN = "It wasn't sent: Moodle doesn't show any activity of {name} open to students."
DATES_MOVED = "It wasn't sent: the dates it depends on changed. Ask for the message again with the new date."
DATES_FAILED = "It wasn't sent: the new dates weren't all saved in Moodle."
LEFT = "It wasn't sent: a student it was for is no longer in the group's list."
COURSE_CHANGED = "It wasn't sent: the course changed since you approved it."
ALL_IN = "Nobody was missing it any more, so no message was sent."
CUT_OFF = "MUS+AI closed while sending it. Check Messages before you send it again."
WORDS = (PAST, TOO_FAR, CLOSED, NOTHING_OPEN, DATES_MOVED, DATES_FAILED, LEFT, COURSE_CHANGED, ALL_IN, CUT_OFF)

_MONTH = ("enero|febrero|marzo|abril|mayo|junio|julio|agosto|sep?tiembre|octubre|noviembre|diciembre|january|february|"
          "march|april|may|june|july|august|september|october|november|december")
#: A text that names a day or a time stops being true when the dates move.
_NAMES_A_DAY = re.compile(
    rf"\b(?:{_MONTH}|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|(?:mon|tues|wednes|thurs|fri|satur|sun)day|"
    r"hoy|mañana|today|tonight|tomorrow|\d{1,2}:\d{2}|\d{1,2} ?[ap]\.? ?m|\d{1,2}[/-]\d{1,2}|\d+ (?:d[ií]as?|days?|horas?|hours?))\b",
    re.IGNORECASE)


class NotNow(Exception):
    """Moodle couldn't be read, or something else is using the course: try again later."""


class Stop(Exception):
    """The message must not go out. `template` is English for `msg()`, already filled in."""


# ── when ──────────────────────────────────────────────────────────────────────

def awake(when: datetime, *, later: bool = True) -> datetime:
    """`when`, out of the night: later in the morning, or earlier in the evening for a reminder before something."""
    if MORNING <= when.hour < NIGHT:
        return when
    if when.hour < MORNING:
        day = when if later else when - timedelta(days=1)
    else:
        day = when + timedelta(days=1) if later else when
    return day.replace(hour=MORNING if later else EVENING, minute=0, second=0, microsecond=0)


def moment(event: datetime, when: dict) -> datetime:
    """When a message tied to a date goes out: right then, or `days` and `hours` around it, or that day at `time`."""
    days, hours = when.get("days") or 0, when.get("hours") or 0
    if when.get("time"):
        hour, minute = map(int, when["time"].split(":"))
        return (event + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if not days and not hours:
        return awake(event + AFTER_OPENING)
    at = event + timedelta(days=days, hours=hours)
    return at if hours else awake(at, later=days > 0)


def plan(sess: Session, course: Course, schedule=None) -> dict:
    """`{id: {"name", "opens", "closes", "period", "activities"}}`: what a message can be tied to, by period key and
    by activity id. Empty while the dates are only MUS+AI's suggestion. `schedule`: a plan not saved yet."""
    from musai.assistant.course_dates import own_dates
    from musai.coursedates import editor

    definitions, keys = editor.definitions(sess, course)
    if schedule is None:
        schedule, source = editor.load_with_source(sess, course, definitions)
        if source == "suggested":
            return {}
    dated = editor.dated_activities(sess, course, keys)
    out = {}
    for item in definitions:
        window = schedule.windows.get(item["key"])
        inside = [cmid for cmid, info in dated.items() if info["period"] == item["key"]]
        if window is not None and inside:
            out[item["key"]] = {"name": item["label"], "opens": window.opens, "closes": window.closes, "period": True,
                                "activities": inside}
    for cmid, info in dated.items():
        opens, closes = own_dates(schedule, cmid, info)
        out[cmid] = {"name": info["name"], "opens": opens, "closes": closes, "period": False, "activities": [cmid]}
    return out


# ── scheduling and taking off ─────────────────────────────────────────────────

def add(sess: Session, professor: Professor, course: Course, chat_job: int, card: dict, *,
        dates_job: Optional[int] = None) -> ScheduledMessage:
    """Put an approved card on the schedule. After a date change (`dates_job`), it waits for that to finish."""
    when = card["when"]
    due = _utc(datetime.fromisoformat(when["at"]))
    scope = {name: card.get(name) for name in ("text", "who", "mode", "activity", "cmid", "recipients", "opened")}
    scope |= {"when": when, "host": course_host(course), "course": str(course.moodle_course_id)}
    row = ScheduledMessage(course_id=course.id, professor_id=professor.id, chat_job=chat_job, due_at=due, check_at=due,
                           scope=scope, state="waiting" if dates_job else "scheduled", job_id=dates_job)
    sess.add(row)
    sess.flush()
    old = sess.get(ScheduledMessage, card["replaces"]) if card.get("replaces") else None
    if old is not None and old.course_id == course.id and old.state in ("waiting", "scheduled", "needs_review"):
        old.state = "cancelled"
        _log(sess, "work_unscheduled", old, course, professor)
    _log(sess, "work_scheduled", row, course, professor)
    return row


def name(scope: dict) -> str:
    """How lists call a message: its first words."""
    words = " ".join(line.strip() for line in str(scope.get("text") or "").splitlines() if line.strip())
    return words if len(words) <= 70 else words[:69].rstrip() + "…"


def _log(sess, action, row, course, professor) -> None:
    audit.log(sess, action, actor=professor.email, env=course.moodle_env, target=f"course:{course.id}", dry_run=False,
              detail={"job": row.chat_job, "items": [{"kind": MESSAGE, "name": name(row.scope),
                                                      "due": _local(row.due_at).isoformat()}]})


def cancel(sess: Session, professor: Professor, course: Course, row_id: int) -> Optional[ScheduledMessage]:
    """Take it off, if it hasn't started. The caller commits."""
    done = sess.execute(update(ScheduledMessage).where(
        ScheduledMessage.id == row_id, ScheduledMessage.course_id == course.id,
        ScheduledMessage.professor_id == professor.id,
        ScheduledMessage.state.in_(("waiting", "scheduled", "needs_review", "missed"))).values(state="cancelled"))
    if done.rowcount != 1:
        return None
    row = sess.get(ScheduledMessage, row_id, populate_existing=True)
    _log(sess, "work_unscheduled", row, course, professor)
    return row


def coming(sess: Session, course_id: int) -> list[ScheduledMessage]:
    """This course's messages still to be sent, soonest first."""
    return list(sess.exec(select(ScheduledMessage).where(
        ScheduledMessage.course_id == course_id, ScheduledMessage.state.in_(("waiting", "scheduled")))
        .order_by(ScheduledMessage.due_at)))


# ── keeping it true until its time ────────────────────────────────────────────

def settle() -> None:
    """A look at the local database: finish what a job decided, move or stop what a date change touched."""
    now = datetime.utcnow()
    with Session(engine) as sess:
        rows = sess.exec(select(ScheduledMessage).where(
            ScheduledMessage.state.in_(("waiting", "scheduled", "sending")))).all()
        for row in rows:
            if row.state == "sending":
                _settle_send(sess, row)
            elif row.state == "waiting":
                _settle_dates(sess, row, now)
            elif row.due_at < now - KEEP:
                row.state = "missed"
            else:
                _follow(sess, row, now)
            sess.add(row)
        sess.commit()


def _job(sess, job_id) -> Optional[dict]:
    row = sess.get(JobRequest, job_id) if job_id else None
    return jobs.as_dict(row) if row else None


def _settle_send(sess, row) -> None:
    job = _job(sess, row.job_id)
    if job is None or jobs.interrupted(job) or job["stale"]:
        row.state, row.note = "needs_review", CUT_OFF
    elif job["status"] == "failed" and job["result"].get("roster_stale") and not row.scope.get("refresh"):
        # Students came or left since it was approved, and it is for everyone: nothing went out, so read the group
        # again and send it to the one Moodle has now. Once.
        row.scope, row.state = {**row.scope, "refresh": True}, "scheduled"
        row.job_id, row.check_at = None, datetime.utcnow()
    elif not job["running"]:
        row.state = "sent" if job["status"] == "done" else "needs_review"
        row.note = None if row.state == "sent" else str(job["result"].get("error") or "") or CUT_OFF


def _settle_dates(sess, row, now) -> None:
    job = _job(sess, row.job_id)
    if job is not None and job["running"] and not job["stale"] and not jobs.interrupted(job):
        return
    result = (job or {}).get("result") or {}
    failed = len(result.get("failures") or ())
    if result.get("ok") or (failed and failed < int(result.get("total") or 0) and row.scope["when"].get("of")):
        # Some dates not saved: a message tied to a date still has its own check in Moodle that day.
        row.state, row.job_id = "scheduled", None
        if row.scope["when"].get("after_dates"):
            row.due_at = row.check_at = now
    else:
        row.state, row.note = "needs_review", DATES_FAILED


def _follow(sess, row, now) -> None:
    """The date it hangs from moved: the message moves with it, unless its text names a day."""
    when = row.scope["when"]
    if not when.get("of"):
        return
    course = sess.get(Course, row.course_id)
    owner = sess.get(Professor, row.professor_id)
    if course is None or owner is None or jobs.running_for(owner.email, "course_dates", target=course.id):
        return
    found = plan(sess, course).get(when["of"])
    event = found and found[when["edge"]]
    if event and event.isoformat() == when["event"]:
        return
    due = event and _utc(moment(event, when))
    if not due or due <= now or _NAMES_A_DAY.search(row.scope["text"]):
        row.state, row.note = "needs_review", DATES_MOVED
        return
    row.scope = {**row.scope, "when": {**when, "event": event.isoformat(), "at": _local(due).isoformat()}}
    row.due_at = row.check_at = due
    _log(sess, "work_scheduled", row, course, owner)


# ── its time came ─────────────────────────────────────────────────────────────

def on_its_day(row) -> bool:
    return _local(row.due_at).date() == _local(datetime.utcnow()).date()


def due(professor_id: Optional[int] = None) -> list[int]:
    """The messages to send now, oldest first."""
    now = datetime.utcnow()
    query = select(ScheduledMessage.id).where(ScheduledMessage.state == "scheduled", ScheduledMessage.due_at <= now,
                                              ScheduledMessage.check_at <= now)
    if professor_id is not None:
        query = query.where(ScheduledMessage.professor_id == professor_id)
    with Session(engine) as sess:
        return list(sess.exec(query.order_by(ScheduledMessage.due_at).limit(10)))


def _open_now(professor, course, wanted: dict) -> dict:
    """`{activity id: open to students now}` for the visible ones in `wanted` (`{id: type}`), read from Moodle."""
    from musai.automation.credentials import resolve_for_professor
    from musai.coursebuild.content_moodle import connect
    from musai.coursedates import current

    identity = resolve_for_professor(professor, system="moodle")
    with connect(int(course.moodle_course_id), identity, host=course_host(course)) as site:
        state = site.state()
        tabs = {str(section["id"]): bool(section["visible"]) for section in state["section"]}
        seen = [str(cm["id"]) for cm in state["cm"] if str(cm["id"]) in wanted and cm.get("visible")
                and tabs.get(str(cm["sectionid"]))]
        readings = current.read_on(site.page, site.origin, course.moodle_course_id,
                                   [{"cmid": cmid, "modname": wanted[cmid]} for cmid in seen])
    now, out = _local(datetime.utcnow()), {}
    for cmid, reading in readings.items():
        if reading.get("error"):
            raise NotNow
        opens, closes = current.window_dates(reading)
        out[cmid] = (opens is None or opens <= now) and (closes is None or closes > now)
    return out


def _check_open(sess, professor, course, target: str) -> None:
    """Raise unless Moodle shows open to students what the message says is open. Hidden activities don't count,
    nor those the plan opens later or has closed."""
    from musai.coursedates import current

    planned = plan(sess, course)
    found = planned.get(target)
    if found is None:
        raise Stop(DATES_MOVED)
    now = _local(datetime.utcnow())
    kinds = {item["cmid"]: item["modname"] for item in current.targets(sess, course)}
    wanted = {cmid: kinds[cmid] for cmid in found["activities"] if cmid in kinds
              and (planned[cmid]["opens"] is None or planned[cmid]["opens"] <= now)
              and (planned[cmid]["closes"] is None or planned[cmid]["closes"] > now)}
    sess.commit()  # Moodle takes a while: hold nothing
    states = _open_now(professor, course, wanted) if wanted else {}
    if not any(states.values()):
        raise Stop(NOTHING_OPEN.format(name=found["name"]))
    closed = [planned[cmid]["name"] for cmid, is_open in states.items() if not is_open]
    if closed:
        shown = ", ".join(closed[:5]) + (" …" if len(closed) > 5 else "")
        raise Stop(CLOSED.format(names=shown))


def _refresh_group(professor, course) -> None:
    """What "Update the Gradebook" does: the group's list, as Moodle has it now."""
    from musai.web.routes_course import _gradebook_work

    if not _gradebook_work(0, professor.id, course.id).get("ok"):  # 0: no job page follows this one
        raise NotNow


def _recipients(sess, professor, course, scope) -> list[str]:
    from musai.assistant import course_messages
    from musai.messaging import store

    roster = {student.matricula: student for student in store.enrolled_students(sess, course.id)}
    if scope["who"] == course_messages.EVERYONE:
        return sorted(roster)
    if scope["who"] == course_messages.STUDENTS:
        chosen = [item["matricula"] for item in scope["recipients"]]
        if not set(chosen) <= set(roster):
            raise Stop(LEFT)
        return chosen
    activity = course_messages._activities(sess, course).get(str(scope.get("cmid") or ""))
    if activity is None:
        raise Stop(COURSE_CHANGED)
    try:
        return course_messages.missing_students(professor, course, activity, roster, lambda step: None)
    except course_messages.Question:
        raise NotNow from None


def send(row_id: int) -> None:
    """Check one due message against Moodle and hand it to the sender. Never raises."""
    now = datetime.utcnow()
    with Session(engine) as sess:
        lease = sess.execute(update(ScheduledMessage).where(
            ScheduledMessage.id == row_id, ScheduledMessage.state == "scheduled", ScheduledMessage.due_at <= now,
            ScheduledMessage.check_at <= now).values(check_at=now + RETRY))
        sess.commit()
        if lease.rowcount != 1:
            return
    try:
        state, values = _send(row_id)
    except NotNow:
        return
    except Exception as exc:
        LOG.warning("Scheduled message %s could not be checked (%s)", row_id, type(exc).__name__)
        return
    with Session(engine) as sess:
        # Only from `scheduled`: the professor may have canceled it while Moodle was being read.
        sess.execute(update(ScheduledMessage).where(ScheduledMessage.id == row_id, ScheduledMessage.state == "scheduled")
                     .values(state=state, **values))
        sess.commit()


def _send(row_id: int) -> tuple[str, dict]:
    from musai.automation.credentials import CredentialsMissing
    from musai.automation.messaging import MessagingRefused
    from musai.messaging import jobs as sender

    with Session(engine, expire_on_commit=False) as sess:
        row = sess.get(ScheduledMessage, row_id)
        course, professor = sess.get(Course, row.course_id), sess.get(Professor, row.professor_id)
        scope = row.scope
        if (course is None or professor is None or course.professor_id != professor.id or course.catalog_only
                or course_host(course) != scope["host"] or str(course.moodle_course_id) != scope["course"]):
            return "needs_review", {"note": COURSE_CHANGED}
        if jobs.running_for(professor.email, "course_dates", target=course.id) or jobs.course_busy(course.id):
            sess.execute(update(ScheduledMessage).where(ScheduledMessage.id == row_id)
                         .values(check_at=datetime.utcnow() + SOON))
            sess.commit()
            raise NotNow
        try:
            if scope.get("opened"):
                _check_open(sess, professor, course, scope["opened"])
            if scope.get("refresh"):
                sess.commit()
                _refresh_group(professor, course)
            chosen = _recipients(sess, professor, course, scope)
        except (Stop, CredentialsMissing) as exc:
            return "needs_review", {"note": str(exc)}
        if not chosen:
            return "skipped", {"note": ALL_IN}
        if sess.get(ScheduledMessage, row_id, populate_existing=True).state != "scheduled":
            raise NotNow  # canceled meanwhile
        try:
            job_id = sender.start_selected(course.id, professor_id=professor.id, owner=professor.email,
                                           request_id=f"scheduled-{row_id}" + ("-again" if scope.get("refresh") else ""),
                                           confirmed=True, body=scope["text"],
                                           matriculas=chosen)
        except MessagingRefused as exc:
            return "needs_review", {"note": str(exc)}
        return "sending", {"job_id": job_id}


def tick() -> None:
    """The cloud's pass (off by default, `musai/scheduled_work.py`): nobody can be asked there, so a message whose
    day passed goes to review."""
    settle()
    for row_id in due():
        with Session(engine) as sess:
            row = sess.get(ScheduledMessage, row_id)
            if on_its_day(row):
                late = False
            else:
                late, row.state = True, "missed"
                sess.add(row)
                sess.commit()
        if not late:
            send(row_id)
