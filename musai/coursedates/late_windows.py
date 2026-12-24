"""Open confirmed assignment extensions after the on-time marks have been captured."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import re
import threading
import time
from zoneinfo import ZoneInfo

from sqlalchemy import update
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool

from musai import audit, jobs, paths
from musai.config import settings
from musai.db import engine
from musai.grading.recovery import score
from musai.models import Activity, Course, Grade, LateActivityWindow, Professor, Student
from musai.moodle_spaces import PORTAL, course_host
from musai.sega_periods import normalized

LOG = logging.getLogger(__name__)
#: A professor's own computer checks less often: each check opens a browser for about 30 seconds.
RETRY = timedelta(minutes=30 if paths.MODE == paths.DESKTOP else 10)
MONTHS = {name: index for index, tokens in enumerate((
    "jan january ene enero", "feb february febrero", "mar march marzo", "apr april abr abril",
    "may mayo", "jun june junio", "jul july julio", "aug august ago agosto", "sep sept september septiembre",
    "oct october octubre", "nov november noviembre", "dec december dic diciembre",
), 1) for name in tokens.split()}


def _campus_time():
    return ZoneInfo(settings.timezone)


def _utc(local):
    return local.replace(tzinfo=_campus_time()).astimezone(timezone.utc).replace(tzinfo=None)


def _local(utc):
    return utc.replace(tzinfo=timezone.utc).astimezone(_campus_time()).replace(tzinfo=None)


def submission_time(value):
    """Convert Moodle's explicit timestamp into UTC, leaving ambiguous strings unresolved."""
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return (parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else _utc(parsed)) if ":" in raw else None
    except ValueError:
        pass
    text = normalized(raw).lower().replace(".", "")
    match = re.search(r"(\d{1,2})\s+(?:de\s+)?([a-z]+)\s+(?:de\s+)?(\d{4}),?\s+(\d{1,2}):(\d{2})(?:\s+([ap])\s*m)?$", text)
    if match is None:
        return None
    day, month, year, hour, minute, meridiem = match.groups()
    if month not in MONTHS:
        return None
    hour = int(hour)
    if meridiem and 1 <= hour <= 12:
        hour = hour % 12 + (12 if meridiem == "p" else 0)
    try:
        return _utc(datetime(int(year), MONTHS[month], int(day), hour, int(minute)))
    except ValueError:
        return None


def arm(sess, course, job_id, rules, verified):
    """Persist only deadlines that the Moodle writer just verified."""
    existing = list(sess.exec(select(LateActivityWindow).where(LateActivityWindow.course_id == course.id)))
    for window in existing:
        if window.scope["cmid"] in verified and window.activity_id not in rules and window.state == "waiting":
            window.state = "cancelled"
    now = datetime.utcnow()
    for activity_id, rule in rules.items():
        if rule["cmid"] not in verified:
            continue
        due, close = (_utc(datetime.fromisoformat(rule[name])) for name in ("due", "close"))
        opens = _utc(datetime.fromisoformat(rule.get("opens", rule["due"])))
        if close <= now:
            continue
        window = sess.get(LateActivityWindow, activity_id)
        if window and window.state == "open" and window.closes_at > now:
            continue
        scope = {**rule, "host": course_host(course), "course": str(course.moodle_course_id)}
        if window is None:
            window = LateActivityWindow(activity_id=activity_id, course_id=course.id, professor_id=course.professor_id,
                                        job_id=job_id, scope=scope, due_at=due, closes_at=close, base=rule["base"],
                                        check_at=opens)
        else:
            window.scope, window.due_at, window.closes_at, window.base = scope, due, close, rule["base"]
            window.job_id, window.state, window.opened_at, window.check_at = job_id, "waiting", None, opens
        sess.add(window)


def _matches(window, course, activity):
    return (window.course_id == activity.course_id == course.id and window.professor_id == course.professor_id
            and window.scope["period"] == activity.partial_id
            and window.scope["cmid"] == str(activity.moodle_cmid) and activity.moodle_modname == "assign"
            and window.scope["host"] == course_host(course)
            and window.scope["course"] == str(course.moodle_course_id))


def on_time_captured(rows, captured, due):
    from musai.grading.activity_submission import matricula_from_identity

    for row in rows:
        if row["status"] != "submitted":
            continue
        submitted = submission_time(row.get("submitted_at") or "")
        if submitted is None:
            return False
        if submitted <= due:
            matricula = matricula_from_identity(row.get("email") or "")
            if not row.get("current_grade") or matricula not in captured:
                return False
    return True


def _open(activity_id):
    from musai.automation.credentials import resolve_for_professor
    from musai.coursedates.apply import apply_plan
    from musai.coursedates.plan import ActivityPlan, CoursePlan, FieldChange, PLANNED
    from musai.grading.activity_grader import read_assignment
    from musai.grading.ingest import protected_activity_ids

    with Session(engine, expire_on_commit=False) as sess:
        window = sess.get(LateActivityWindow, activity_id)
        if not window:
            return
        course, activity = sess.get(Course, window.course_id), sess.get(Activity, activity_id)
        professor = sess.get(Professor, window.professor_id)
        if (not course or not activity or not professor or not _matches(window, course, activity)
                or activity_id in protected_activity_ids(sess, course.id)):
            window.state = "cancelled"
            sess.commit()
            return
        if any(jobs.running_for(professor.email, kind, target=course.id)
               for kind in ("course_dates", "activity_grading_queue")) or jobs.course_busy(course.id):
            return
        captured = set(sess.exec(select(Student.matricula).join(Grade).where(
            Grade.activity_id == activity.id, Grade.source == "moodle_csv")))
        identity = resolve_for_professor(professor, system="moodle")
    inventory = read_assignment(course=course, activity=activity, identity=identity)
    if not inventory.get("participants") or not on_time_captured(inventory["rows"], captured, window.due_at):
        return
    due, close = _local(window.due_at), _local(window.closes_at)
    fields = {"duedate": (due,), "cutoffdate": (due, close)}
    target = ActivityPlan(cmid=window.scope["cmid"], modname="assign", name=activity.name,
                          section=window.scope["section"], tab_label=window.scope["tab"], status=PLANNED,
                          expected_dates=fields, changes=[FieldChange("cutoffdate", True, close)])
    if datetime.utcnow() >= window.closes_at:
        return
    with Session(engine) as sess:
        active = sess.get(LateActivityWindow, activity_id)
        if (not active or active.state != "waiting" or active.scope != window.scope
                or any(jobs.running_for(professor.email, kind, target=course.id)
                       for kind in ("course_dates", "activity_grading_queue"))):
            return
        active.opened_at = active.opened_at or datetime.utcnow().replace(second=0, microsecond=0)
        opened_at = active.opened_at
        sess.commit()
    with jobs.writing(course.id, -activity_id) as mine:
        if not mine:
            return  # the next look tries again
        result = apply_plan(idc=window.scope["course"], plan=CoursePlan(window.scope["course"], [target]),
                            dry_run=False, expected_host=window.scope["host"], exact_minutes=True, identity=identity,
                            direct_host="" if window.scope["host"] == PORTAL else window.scope["host"])
    if result.get("ok"):
        with Session(engine) as sess:
            sess.execute(update(LateActivityWindow).where(
                LateActivityWindow.activity_id == activity_id, LateActivityWindow.job_id == window.job_id,
                LateActivityWindow.state == "waiting"
            ).values(state="open", opened_at=opened_at))
            audit.log(sess, "late_work_opened", actor=professor.email, env=course.moodle_env, dry_run=False,
                      target=f"course:{course.id} cmid:{window.scope['cmid']}",
                      detail={"activity": activity.name, "due": due.isoformat(), "closes": close.isoformat(), "job": window.job_id})
            sess.commit()


def due_windows(*, professor_id=None):
    """Expire the windows whose time has passed, and return the activities to check now, oldest first."""
    now = datetime.utcnow()
    with Session(engine) as sess:
        sess.execute(update(LateActivityWindow).where(LateActivityWindow.state == "waiting",
                     LateActivityWindow.closes_at <= now).values(state="expired"))
        query = select(LateActivityWindow.activity_id).where(
            LateActivityWindow.state == "waiting", LateActivityWindow.due_at < now, LateActivityWindow.check_at <= now)
        if professor_id is not None:
            query = query.where(LateActivityWindow.professor_id == professor_id)
        activity_ids = list(sess.exec(query.order_by(LateActivityWindow.check_at).limit(10)))
        sess.commit()
    return activity_ids


def check(activity_id):
    """Check one due activity in Moodle and open its late window if its on-time marks are captured.
    Never raises. Nobody else checks it again until RETRY has passed."""
    now = datetime.utcnow()
    with Session(engine) as sess:
        lease = sess.execute(update(LateActivityWindow).where(
            LateActivityWindow.activity_id == activity_id, LateActivityWindow.state == "waiting",
            LateActivityWindow.check_at <= now, LateActivityWindow.closes_at > now
        ).values(check_at=now + RETRY))
        sess.commit()
        if lease.rowcount != 1:
            return
    try:
        _open(activity_id)
    except Exception as exc:
        LOG.warning("Late window check for activity %s could not complete (%s)", activity_id, type(exc).__name__)


def tick():
    for activity_id in due_windows():
        check(activity_id)


#: Minimum seconds between request-driven checks in one process.
ON_REQUEST_INTERVAL_S = 60.0
_last_request_check = float("-inf")
_request_check_lock = threading.Lock()


def run_due_checks() -> None:
    """One pass of the scheduled grading and late window checks. Never raises.

    Does nothing while the owner's "Scheduled work" switch is off (`musai/scheduled_work.py`).
    """
    from musai import scheduled_work
    from musai.coursedates import scheduled_grading
    from musai.messaging import scheduled

    if not scheduled_work.enabled():
        return

    for check in (scheduled_grading.tick, tick, scheduled.tick):
        try:
            check()
        except Exception as exc:
            LOG.warning("Due-work check %s could not complete (%s)", check.__module__, type(exc).__name__)


def maybe_check_on_request() -> bool:
    """Start `run_due_checks` in a thread if the last one began over a minute ago.

    Replaces the always-on loop (task 06, December 13, 2026). The database is already awake
    because a professor is using MUS+AI, so this adds no extra wake time. Due work therefore runs
    at the first signed-in visit after its time, not exactly on time; an on-time guarantee needs
    an external wake-up, which the pilot does not use.
    """
    global _last_request_check
    now = time.monotonic()
    with _request_check_lock:
        if now - _last_request_check < ON_REQUEST_INTERVAL_S:
            return False
        _last_request_check = now
    threading.Thread(target=run_due_checks, name="musai-due-checks", daemon=True).start()
    return True


async def monitor():
    while True:
        await asyncio.sleep(60)
        await run_in_threadpool(run_due_checks)


def apply_score(course, activity, submitted_at, raw_score):
    if activity.id is None:
        return raw_score, ""
    with Session(engine, expire_on_commit=False) as sess:
        window = sess.get(LateActivityWindow, activity.id)
    if not window or window.state == "cancelled":
        return raw_score, ""
    if not _matches(window, course, activity):
        raise ValueError("The assignment mapping changed. Review its late submission dates.")
    submitted = submission_time(submitted_at)
    if submitted is None:
        raise ValueError("Verify the submission time before grading this activity.")
    if submitted <= window.due_at:
        return raw_score, ""
    if window.state != "open" or not window.opened_at or submitted < window.opened_at or submitted > window.closes_at:
        raise ValueError("The submission is outside the verified late window.")
    iso = lambda value: value.replace(tzinfo=timezone.utc).isoformat()
    decision = score(raw_pct=raw_score, submitted_at=iso(submitted), original_due=iso(window.due_at),
                     closes_at=iso(window.closes_at), baseline_pct=None,
                     multiplier=Decimal(window.base) / Decimal(100), opens_at=iso(window.opened_at))
    adjusted = decision["effective_pct"]
    return adjusted, f"Late submission · {raw_score:g}/100 × {window.base}% = {adjusted:g}/100."
