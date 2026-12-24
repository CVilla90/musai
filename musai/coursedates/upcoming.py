"""What MUS+AI will do on its own later: the Scheduled tab's list, and taking something off it.

It reads what the date plan already armed (`scheduled_grading`, `late_windows`) and the messages approved for later
(`messaging.scheduled`), and starts nothing.

Removing is done here and not through the chat, so it works with no internet and with no AI usage left. It
changes the saved date plan as well as the armed run: a run cancelled on its own would come back the next
time any date of the course changes, because the plan arms its runs again.

🔴 Nothing here writes to Moodle or SEGA. Late work that has not opened yet leaves its activities as Moodle
has them: closed after their own date.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import update
from sqlmodel import Session, select

from musai.coursedates.late_windows import _local
from musai.coursedates.scheduled_grading import activity_cmid
from musai.messaging import scheduled as messages
from musai.models import (Activity, Course, JobRequest, LateActivityWindow, Partial, Professor, ScheduledGradingRun,
                          ScheduledMessage)

PERIOD, ACTIVITY, LATE_GRADES, LATE = "period", "activity", "late_grades", "late"
MESSAGE = messages.MESSAGE
KINDS = (PERIOD, ACTIVITY, LATE_GRADES, LATE, MESSAGE)
#: A run that needs the professor's eyes stays on the page this long; History keeps it afterwards.
REVIEW_DAYS = 14

GONE = "This is no longer scheduled. Reload the page to see what is."
BUSY = "MUS+AI is changing this course's dates now. Try again when it finishes."
STARTED = "This already started, so it can't be canceled."
WORDS = (GONE, BUSY, STARTED)


@dataclass
class Task:
    kind: str
    key: str               # what the Remove button sends back
    course: Course
    name: str              # the period, or the activity
    due: datetime          # local time
    state: str             # scheduled | running | review | open | missed (late work that never opened)
    activities: list[str] = field(default_factory=list)
    sega: bool = False
    closes: datetime | None = None   # late work: until when
    base: int | None = None          # late work: what it is worth, in percent
    job_id: int | None = None
    message: dict | None = None      # a message: what was approved (`ScheduledMessage.scope`)
    note: str = ""                   # why it needs the professor, in English for `msg()`

    @property
    def overdue(self) -> bool:
        return self.state == "scheduled" and self.due <= _local(datetime.utcnow())


def tasks(sess: Session, professor: Professor, course: Course | None = None) -> list[Task]:
    """Everything scheduled for this professor (in one course, or in all), soonest first."""
    now = datetime.utcnow()
    runs = select(ScheduledGradingRun).where(
        ScheduledGradingRun.professor_id == professor.id,
        ScheduledGradingRun.state.in_(("scheduled", "running", "needs_review")))
    windows = select(LateActivityWindow).where(
        LateActivityWindow.professor_id == professor.id, LateActivityWindow.closes_at > now - timedelta(days=REVIEW_DAYS),
        LateActivityWindow.state.in_(("waiting", "open", "expired")))
    if course is not None:
        runs = runs.where(ScheduledGradingRun.course_id == course.id)
        windows = windows.where(LateActivityWindow.course_id == course.id)
    courses: dict[int, Course | None] = {}

    def course_of(course_id):
        if course_id not in courses:
            found = sess.get(Course, course_id)
            courses[course_id] = found if found and found.professor_id == professor.id else None
        return courses[course_id]

    out = []
    for run in sess.exec(runs.order_by(ScheduledGradingRun.due_at)):
        home, partial = course_of(run.course_id), sess.get(Partial, run.partial_id)
        if home is None or partial is None:
            continue
        if run.state == "needs_review" and run.due_at < now - timedelta(days=REVIEW_DAYS):
            continue
        ids = [item[0] for item in run.scope.get("activities") or ()]
        if run.phase == "extension":
            ids = [int(activity_id) for activity_id in run.scope.get("late_activities") or {}]
        names = [activity.name for activity in (sess.get(Activity, activity_id) for activity_id in ids) if activity]
        single = activity_cmid(run.phase) is not None
        out.append(Task(ACTIVITY if single else LATE_GRADES if run.phase == "extension" else PERIOD, f"run-{run.id}", home,
                        names[0] if single and names else partial.name, _local(run.due_at),
                        "review" if run.state == "needs_review" else run.state, names, bool(run.auto_sega),
                        job_id=run.job_id))
    periods: dict[tuple, Task] = {}
    for window in sess.exec(windows.order_by(LateActivityWindow.due_at)):
        home, activity = course_of(window.course_id), sess.get(Activity, window.activity_id)
        partial = sess.get(Partial, window.scope.get("period")) if window.scope.get("period") else None
        if home is None or activity is None or partial is None:
            continue
        opens = datetime.fromisoformat(window.scope["opens"]) if window.scope.get("opens") else _local(window.due_at)
        if window.closes_at <= now and window.state == "open":
            continue  # it opened and closed as planned
        state = "open" if window.state == "open" else "missed" if window.closes_at <= now else "scheduled"
        task = periods.setdefault((partial.id, state), Task(
            LATE, f"late-{partial.id}", home, partial.name, opens, state, closes=_local(window.closes_at), base=window.base))
        task.activities.append(activity.name)
        task.due, task.closes = min(task.due, opens), max(task.closes, _local(window.closes_at))
    waiting = select(ScheduledMessage).where(
        ScheduledMessage.professor_id == professor.id, ScheduledMessage.due_at > now - timedelta(days=REVIEW_DAYS),
        ScheduledMessage.state.in_(("waiting", "scheduled", "sending", "needs_review", "missed")))
    if course is not None:
        waiting = waiting.where(ScheduledMessage.course_id == course.id)
    for row in sess.exec(waiting):
        home = course_of(row.course_id)
        if home is not None:
            out.append(Task(MESSAGE, f"message-{row.id}", home, messages.name(row.scope), _local(row.due_at),
                            {"waiting": "scheduled", "sending": "running", "needs_review": "review"}.get(row.state, row.state),
                            job_id=row.job_id if row.state in ("sending", "needs_review") else None,
                            message=row.scope, note=row.note or ""))
    return sorted([*out, *periods.values()], key=lambda task: (task.due, task.key))


def remove(sess: Session, professor: Professor, course: Course, key: str) -> tuple[str, dict]:
    """Take one task off the schedule and out of the plan: `("", what was removed)`, or why not.

    The caller checked that the course is this professor's. Commits.
    """
    from musai import audit, jobs
    from musai.assistant.course_dates import covered
    from musai.coursedates import editor, store

    kind, _, number = key.partition("-")
    row_id = int(number) if number.isdigit() else 0
    if kind == MESSAGE:
        row = messages.cancel(sess, professor, course, row_id)
        sess.commit()
        return ("", {"kind": MESSAGE, "name": messages.name(row.scope)}) if row else (STARTED, {})
    # The same lock as the Dates job and the run's own start, so a run can't begin while it is being removed.
    sess.execute(update(Course).where(Course.id == course.id).values(id=Course.id))
    if jobs.running_for(professor.email, "course_dates", target=course.id):
        return BUSY, {}
    definitions, keys = editor.definitions(sess, course)
    plan, source = editor.load_with_source(sess, course, definitions)
    if kind == "run":
        run = sess.get(ScheduledGradingRun, row_id, populate_existing=True)
        if run is None or run.course_id != course.id or run.professor_id != professor.id:
            return GONE, {}
        if run.state != "scheduled":
            return (STARTED if run.state in ("running", "done", "needs_review") else GONE), {}
        partial, cmid = sess.get(Partial, run.partial_id), activity_cmid(run.phase)
        cancelled = [run]
        if cmid is not None:
            activity = sess.exec(select(Activity).where(Activity.course_id == course.id,
                                                        Activity.moodle_cmid == cmid)).first()
            removed = {"kind": ACTIVITY, "name": activity.name if activity else cmid}
            plan = plan.model_copy(update={"graded_activities": {
                other: item for other, item in plan.graded_activities.items() if other != cmid}})
        else:
            # A period is one thing in the plan: its late work is graded with it, or not at all.
            cancelled = sess.exec(select(ScheduledGradingRun).where(
                ScheduledGradingRun.partial_id == run.partial_id, ScheduledGradingRun.course_id == course.id,
                ScheduledGradingRun.state == "scheduled",
                ScheduledGradingRun.phase.in_(("original", "extension")))).all()
            removed = {"kind": PERIOD, "name": partial.name if partial else ""}
            plan = plan.model_copy(update={"grading_periods": [
                period for period in covered(plan, definitions) if period != keys.get(run.partial_id)]})
    elif kind == "late":
        partial = sess.get(Partial, row_id)
        waiting = sess.exec(select(LateActivityWindow).where(
            LateActivityWindow.course_id == course.id, LateActivityWindow.professor_id == professor.id,
            LateActivityWindow.state == "waiting")).all()
        cancelled = [window for window in waiting if window.scope.get("period") == row_id]
        if partial is None or partial.course_id != course.id or not cancelled:
            return GONE, {}
        # The grading of that late work goes too: with no late work it would only stop and ask for review.
        cancelled += sess.exec(select(ScheduledGradingRun).where(
            ScheduledGradingRun.partial_id == row_id, ScheduledGradingRun.state == "scheduled",
            ScheduledGradingRun.phase == "extension")).all()
        removed = {"kind": LATE, "name": partial.name}
        window = plan.windows.get(keys.get(row_id))
        if window is not None:
            off = (window.late or plan.late).model_copy(update={"enabled": False})
            plan = plan.model_copy(update={"windows": plan.windows | {
                keys[row_id]: window.model_copy(update={"late": off})}})
    else:
        return GONE, {}
    plan = editor.Schedule.model_validate(editor.kept_grading(plan).model_dump())
    for row in cancelled:
        row.state = "cancelled"
        sess.add(row)
    audit.log(sess, "work_unscheduled", actor=professor.email, env=course.moodle_env, target=f"course:{course.id}",
              dry_run=False, detail={"items": [removed]})
    if source == "saved":  # a suggested calendar must not become the course's plan here
        store.save_settings(sess, course.id, date_editor=plan.model_dump(mode="json"))
    sess.commit()
    return "", removed


def record_changes(sess: Session, course_id: int, job_id: int, before: dict[int, bool], *, actor: str) -> None:
    """After a Dates job armed its runs, write down what is newly scheduled and what no longer is.

    `before` is `{run id: saves to SEGA}` for the runs that were waiting when the job started. A run whose time
    did not change keeps its row, so only real changes are told. The caller commits.
    """
    from musai import audit

    names = {}

    def name(run):
        cmid = activity_cmid(run.phase)
        if run.id not in names:
            partial = sess.get(Partial, run.partial_id)
            activity = sess.exec(select(Activity).where(Activity.course_id == course_id,
                                                        Activity.moodle_cmid == cmid)).first() if cmid else None
            names[run.id] = activity.name if activity else partial.name if partial else ""
        return names[run.id]

    def item(run):
        kind = ACTIVITY if activity_cmid(run.phase) else LATE_GRADES if run.phase == "extension" else PERIOD
        return {"kind": kind, "name": name(run), "due": _local(run.due_at).isoformat(), "sega": bool(run.auto_sega)}

    sess.flush()
    runs = sess.exec(select(ScheduledGradingRun).where(ScheduledGradingRun.course_id == course_id)).all()
    added = [run for run in runs if run.state == "scheduled" and before.get(run.id) != run.auto_sega]
    moved = {(run.partial_id, run.phase) for run in added}
    dropped = [run for run in runs if run.id in before and run.state == "cancelled"
               and (run.partial_id, run.phase) not in moved]
    items = [item(run) for run in sorted(added, key=lambda run: run.due_at)]
    late: dict[int, dict] = {}
    for window in sess.exec(select(LateActivityWindow).where(LateActivityWindow.course_id == course_id,
                                                             LateActivityWindow.job_id == job_id,
                                                             LateActivityWindow.state == "waiting")):
        partial = sess.get(Partial, window.scope.get("period"))
        closes = _local(window.closes_at).isoformat()
        entry = late.setdefault(window.scope.get("period"), {
            "kind": LATE, "name": partial.name if partial else "", "due": closes, "base": window.base})
        entry["due"] = max(entry["due"], closes)
    items += late.values()
    env = sess.get(Course, course_id).moodle_env
    if items:
        audit.log(sess, "work_scheduled", actor=actor, env=env, target=f"course:{course_id}", dry_run=False,
                  detail={"job": job_id, "items": items})
    if dropped:
        audit.log(sess, "work_unscheduled", actor=actor, env=env, target=f"course:{course_id}", dry_run=False,
                  detail={"job": job_id, "items": [{"kind": item(run)["kind"], "name": name(run)} for run in dropped]})
