"""Scheduled work on the professor's own computer: what is due, asking first, one task at a time.

*When* and *whether* are decided here. The work itself is the code every mode uses
(`coursedates.scheduled_grading` and `coursedates.late_windows`), with all its checks: it re-reads
the course before starting, stops if something changed, and never repeats a task that was cut off.

The owner's decisions (December 21, 2026):

* By default everything asks first, on time or overdue, in one small window with "Start now" and
  "Later". "Later" asks again in an hour and at the next start.
* Opening late work is light (about 30 seconds), so it runs without asking while at least
  `LIGHT_FREE_MB` of memory is free. Grading always asks.
* A message to students was approved word for word, so on its day it goes out without asking. After that day it
  always asks, whatever the setting says (December 23, 2026).
* "Don't ask for confirmation on scheduled tasks" in Settings turns the question off.
"""

import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlmodel import Session, select

from musai import jobs, switches
from musai.automation import browser_flags
from musai.coursedates import late_windows, scheduled_grading
from musai.db import engine
from musai.desktop import preferences, win
from musai.messaging import scheduled as messages
from musai.models import (Activity, Course, JobRequest, LateActivityWindow, Partial, Professor, ScheduledGradingRun,
                          ScheduledMessage)

GRADE, LATE, MESSAGE = "grade", "late", "message"
LATER = timedelta(hours=1)
LIGHT_FREE_MB = 1000
#: Seconds between looks. Each look is a couple of small queries on a local file.
PAUSE = 20
#: Minutes to grade one activity, until this professor's own times are known.
FIRST_GUESS = (1, 3)
_log = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class Task:
    """One due task, as the window shows it."""

    kind: str
    id: int
    course: str
    name: str          # the period, or the activity
    due: datetime      # local time
    activities: int = 1
    sega: bool = False
    minutes: tuple[int, int] = (1, 1)
    today: bool = True  # still the day it was planned for

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"


def _course_name(course: Course) -> str:
    return " · ".join(part for part in (course.group_code, course.subject) if part)


def _minutes_per_activity(sess: Session, email: str) -> tuple[float, float]:
    """From this professor's last grading jobs, or a first guess with fewer than three."""
    rows = sess.exec(select(JobRequest).where(
        JobRequest.requested_by == email, JobRequest.kind == scheduled_grading.QUEUE_KIND,
        JobRequest.status == "done", JobRequest.finished_at.is_not(None)
    ).order_by(JobRequest.id.desc()).limit(10)).all()
    times = []
    for row in rows:
        count = len(jobs.as_dict(row)["params"].get("activities") or [])
        if count:
            times.append((row.finished_at - row.created_at).total_seconds() / 60 / count)
    return (min(times), max(times)) if len(times) >= 3 else FIRST_GUESS


def due_tasks(professor_id: int) -> list[Task]:
    """What is due now for this professor, oldest first. Looks only at the local database.

    A late window whose period still waits to be graded is left out: it can't open before the
    on-time marks are captured, so checking it would only open a browser for nothing.
    """
    windows = late_windows.due_windows(professor_id=professor_id)
    with Session(engine) as sess:
        professor = sess.get(Professor, professor_id)
        if professor is None:
            return []
        low, high = _minutes_per_activity(sess, professor.email)
        tasks, waiting = [], set()
        for run in sess.exec(select(ScheduledGradingRun).where(
                ScheduledGradingRun.professor_id == professor_id, ScheduledGradingRun.state == "scheduled",
                ScheduledGradingRun.due_at <= datetime.utcnow()).order_by(ScheduledGradingRun.due_at).limit(15)):
            course, partial = sess.get(Course, run.course_id), sess.get(Partial, run.partial_id)
            if course is None or partial is None:
                continue
            count = max(1, len(run.scope.get("activities") or ()))
            name, cmid = partial.name, scheduled_grading.activity_cmid(run.phase)
            if cmid is not None:
                activity = sess.exec(select(Activity).where(
                    Activity.course_id == course.id, Activity.moodle_cmid == cmid)).first()
                name = activity.name if activity else name
            if run.phase == "original":
                waiting.add(run.partial_id)
            tasks.append(Task(GRADE, run.id, _course_name(course), name, late_windows._local(run.due_at), count,
                              bool(run.auto_sega), (max(1, math.ceil(low * count)), max(1, math.ceil(high * count)))))
        for activity_id in windows:
            window = sess.get(LateActivityWindow, activity_id)
            course, activity = sess.get(Course, window.course_id), sess.get(Activity, activity_id)
            if course is None or activity is None or window.scope.get("period") in waiting:
                continue
            tasks.append(Task(LATE, activity_id, _course_name(course), activity.name, late_windows._local(window.due_at)))
        for message_id in messages.due(professor_id):
            message = sess.get(ScheduledMessage, message_id)
            course = sess.get(Course, message.course_id)
            if course is not None:
                tasks.append(Task(MESSAGE, message_id, _course_name(course), messages.name(message.scope),
                                  late_windows._local(message.due_at), today=messages.on_its_day(message)))
    return tasks


class Scheduler:
    """Runs in one thread of the desktop app. Pages and windows only call `waiting`, `start_now`
    and `later`."""

    def __init__(self, professor_id: Callable[[], int | None], *, ask: Callable[[], None] = lambda: None,
                 stop_asking: Callable[[], None] = lambda: None):
        self._professor_id, self._ask, self._stop_asking = professor_id, ask, stop_asking
        self._lock = threading.Lock()
        self._approved: set[str] = set()
        self._waiting: list[Task] = []
        self._quiet_until = datetime.min
        self._asking = False
        self._wake = threading.Event()
        self._stop = False
        self.opening = False  # late work in Moodle, or the checks before a message, now

    # ── called from pages and windows ────────────────────────────────────────

    def waiting(self) -> list[Task]:
        """What needs the professor's answer now."""
        with self._lock:
            return list(self._waiting)

    def start_now(self, keys: list[str]) -> int:
        """Approve the tasks the professor saw, and only those. Returns how many."""
        with self._lock:
            chosen = {task.key for task in self._waiting} & set(keys)
            self._approved |= chosen
            self._waiting = [task for task in self._waiting if task.key not in chosen]
            self._asking = False
        self._wake.set()
        return len(chosen)

    def later(self) -> None:
        with self._lock:
            self._quiet_until = datetime.utcnow() + LATER
            self._asking = False

    def look_now(self) -> None:
        self._wake.set()

    # ── the thread ───────────────────────────────────────────────────────────

    def run(self) -> None:
        while not self._stop:
            again = False
            try:
                again = self.step()
            except Exception as error:  # one bad look must not end scheduled work for the day
                _log.warning("Scheduled work could not be checked (%s)", type(error).__name__)
            if not again:
                self._wake.wait(PAUSE)
                self._wake.clear()
        win.keep_awake(False)

    def stop(self) -> None:
        self._stop = True
        self._wake.set()

    def _may_start(self, task: Task, ask_first: bool) -> bool:
        if task.key in self._approved:
            return True
        if task.kind == MESSAGE:
            return task.today
        if not ask_first:
            return True
        free = win.free_memory_mb()
        return task.kind == LATE and free is not None and free >= LIGHT_FREE_MB

    def step(self) -> bool:
        """One look. Starts at most one task; True when one was run and it's worth looking again."""
        professor_id = self._professor_id()
        if professor_id is None:
            win.keep_awake(False)
            self._show([])
            return False
        scheduled_grading.settle()
        messages.settle()
        with Session(engine) as sess:
            email = sess.get(Professor, professor_id).email
        busy = jobs.has_live_job(email)
        win.keep_awake(busy)
        # The owner can stop scheduled work in every app (`musai/switches.py`): due tasks stay, and wait.
        tasks = due_tasks(professor_id) if switches.on(switches.SCHEDULED) else []
        ask_first = preferences.read()["ask"]
        with self._lock:
            self._approved &= {task.key for task in tasks}
            ready = [task for task in tasks if self._may_start(task, ask_first)]
        self._show([task for task in tasks if task not in ready])
        if busy or not ready:
            return False
        return self._start(ready[0])

    def _show(self, waiting: list[Task]) -> None:
        with self._lock:
            self._waiting = waiting
            ask = bool(waiting) and not self._asking and datetime.utcnow() >= self._quiet_until
            hide = self._asking and not waiting
            if ask:
                self._asking = True
            elif hide:
                self._asking = False
        if ask:
            self._ask()
        elif hide:
            self._stop_asking()

    def _start(self, task: Task) -> bool:
        if task.kind == GRADE:
            scheduled_grading._launch(task.id)  # its own thread; the next looks wait for it
            return False
        win.keep_awake(True)
        self.opening = True
        try:
            with browser_flags.gently():
                (messages.send if task.kind == MESSAGE else late_windows.check)(task.id)
        finally:
            self.opening = False
            win.keep_awake(False)
        return True
