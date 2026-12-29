"""What MUS+AI changed in one course: "what did I change last week?" in the chat, and the History tab.

Read from the audit log, plus the finished date, Gradebook and message jobs, whose own row says what Moodle
confirmed. `events` tells only real changes MUS+AI verified, never dry runs, checks or attempts. A change made
by hand in Moodle or SEGA leaves no record here, and the answer says so. `stopped` tells what was approved and
did not finish, for the History tab only.

Each action says how its row names the course. Old rows name some targets by Moodle id alone, which two Moodle
spaces can share, so a row that can't be tied to this one course is left out rather than guessed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlmodel import select

from musai import i18n
from musai.models import (Activity, AuditLog, Course, JobRequest, LateActivityWindow, MessageBatch, Partial,
                          ScheduledGradingRun, Semester, Student)

MAX_DAYS = 200
LISTED = 60

#: The kinds of event, each with its color on the History tab: the hue of the tab where that work lives.
CONTENT, DATES, GRADES, SEGA, MESSAGES, BACKUPS, SCHEDULE = (
    "content", "dates", "grades", "sega", "messages", "backups", "schedule")
HUES = {CONTENT: 255, SCHEDULE: 325, GRADES: 140, SEGA: 220, DATES: 295, MESSAGES: 0, BACKUPS: 65}

#: Every sentence, in English. The names in braces are data (a student, an activity, a period).
SAY = {
    "remove_many": "Deleted from Moodle: {n} activities, {tabs} tabs",
    "remove_text": "Cleared the text at the top of the course",
    "remove_many_text": "Deleted from Moodle: {n} activities, {tabs} tabs and the text at the top of the course",
    "remove": "Removed “{name}”", "remove_quiz": "Removed the quiz “{name}”", "hide": "Hid “{name}”",
    "show": "Showed “{name}” to students", "hide_n": "Hid {n} tabs and activities",
    "show_n": "Showed {n} tabs and activities to students", "rename": "Renamed “{was}” to “{name}”",
    "rename_n": "Changed {n} names in Moodle", "move": "Moved “{name}” to “{tab}”",
    "move_n": "Moved {n} activities to “{tab}”", "edit_quiz": "Edited the quiz “{name}”",
    "edit_quiz_1": "Edited the quiz “{name}” and added 1 question",
    "edit_quiz_n": "Edited the quiz “{name}” and added {n} questions",
    "move_quiz": "Moved the quiz “{name}”", "rename_tab": "Renamed a tab to “{name}”",
    "move_tab": "Moved the tab “{name}”", "edit_label": "Changed the text of the label “{name}”", "section": "Created the tab “{name}”",
    "backup_activity": "Made a backup of “{name}”", "format": "Changed the course format",
    "quiz": "Created the quiz “{name}”", "assignment": "Created the homework “{name}”",
    "forum": "Created the forum “{name}”", "book": "Created the book “{name}”", "page": "Created the page “{name}”",
    "label": "Created the label “{name}”", "choice": "Created the poll “{name}”",
    "resource": "Shared the file “{name}”", "folder": "Shared the folder “{name}”", "created": "Created “{name}”",
    "restored_quiz": "Restored the quiz “{name}”", "home_saved": "Changed the home page",
    "home_published": "Published the home page in Moodle",
    "mapping": "Changed the period or category of {names}",
    "mapping_more": "Changed the period or category of {names} and {n} more",
    "category": "Created a grade category", "weights": "Changed the category weights of {period}",
    "computed": "Calculated the grades of {period}", "curve": "Applied the curve to {period}",
    "curve_off": "Removed the curve and the grades set by hand from {period}",
    "by_hand": "Set {student}'s {period} grade by hand to {grade}",
    "extra": "Gave {student} {points} extra credit in {period}",
    "graded_1": "Saved 1 grade in Moodle for “{name}”", "graded_n": "Saved {n} grades in Moodle for “{name}”",
    "graded_many": "Graded {n} activities and saved their grades in Moodle",
    "zeros_1": "Saved 1 zero in Moodle for “{name}”", "zeros_n": "Saved {n} zeros in Moodle for “{name}”",
    "gradebook": "Refreshed the Gradebook from Moodle",
    "sega": "Saved the {evaluation} grades in SEGA, verified",
    "sega_unknown": "Tried to save the {evaluation} grades in SEGA; MUS+AI could not verify the result",
    "recovery": "Prepared a recovery window for {period}, keeping its original grades",
    "recovery_open": "Opened the recovery window in Moodle",
    "backup": "Backed up the course", "restore": "Restored a backup into the course, replacing its content",
    "restore_failed": "Tried to restore a backup into the course; it did not finish",
    "dates_1": "Changed the dates of 1 activity in Moodle", "dates_n": "Changed the dates of {n} activities in Moodle",
    "dates_1_failed": "Changed the dates of 1 activity in Moodle; {failed} could not be changed",
    "dates_n_failed": "Changed the dates of {n} activities in Moodle; {failed} could not be changed",
    "moodle_zeros": "Moodle now counts missing work as 0 in {period}", "moodle_blanks": "Moodle leaves missing work out again in {period}",
    "moodle_zeros_failed": "Moodle's gradebook was not fully changed for {period}",
    "own_dates_1": "Changed the dates of “{name}” for 1 student", "own_dates_n": "Changed the dates of “{name}” for {n} students",
    "own_dates_failed": "Tried to change one student's dates in Moodle; it was not saved",
    "sent_1": "Sent a Moodle message to 1 student", "sent_n": "Sent a Moodle message to {n} students",
    "sent_some": "Sent a Moodle message to {n} of {asked} students",
    "sent_none": "A Moodle message was not sent (students: {asked})",
    "sent_unknown": "Tried to send a Moodle message (students: {asked}); Moodle confirmed {n}, the rest are unknown",
    # The act of scheduling (coursedates.upcoming writes these rows).
    "plan_period": "Scheduled the grading of {name} for {when}",
    "plan_period_sega": "Scheduled the grading of {name} for {when}, then saving it in SEGA",
    "plan_activity": "Scheduled the grading of “{name}” for {when}",
    "plan_late_grades": "Scheduled the grading of {name}'s late work for {when}",
    "plan_late": "Scheduled late work in {name} until {when}, worth {base}%",
    "plan_message": "Scheduled the message “{name}” for {when}",
    "unplan_message": "Took the message “{name}” off the schedule",
    "unplan_period": "Took the grading of {name} off the schedule",
    "unplan_activity": "Took the grading of “{name}” off the schedule",
    "unplan_late_grades": "Took the grading of {name}'s late work off the schedule",
    "unplan_late": "Took late work in {name} off the schedule",
    # What a scheduled run came to.
    "ran_period": "Graded {name} on its own, as scheduled", "ran_activity": "Graded “{name}” on its own, as scheduled",
    "review_period": "The scheduled grading of {name} needs your review",
    "review_activity": "The scheduled grading of “{name}” needs your review",
    "late_missed": "Late work never opened for “{name}”: some on-time work had no grade in the Gradebook in time",
    "passing": "Changed the passing grade from {before} to {grade}",
    "late_opened": "Opened late work for “{name}” in Moodle",
    # Approved work that did not finish (`stopped`).
    "stopped": "This request did not finish: “{request}”", "stopped_backup": "A backup of the course did not finish",
    "stopped_grading": "A grading run did not finish",
}
WORDS = tuple(SAY.values())
#: The names of the kinds, for the History tab's filter and labels.
LABELS = {CONTENT: "Content", SCHEDULE: "Scheduled work", GRADES: "Grades", SEGA: "SEGA", DATES: "Dates",
          MESSAGES: "Messages", BACKUPS: "Backups"}


@dataclass
class Event:
    when: datetime         # UTC
    kind: str
    say: str               # a key of SAY
    values: dict = field(default_factory=dict)
    job: int | None = None
    state: str = "done"    # done | review | failed
    href: str = ""         # the page that shows it, inside the course: "/grader?job_id=7"
    inside: list["Event"] = field(default_factory=list)

    def text(self, lang: str = "en") -> str:
        """The sentence, with its data as it is: a page must escape it (Jinja does)."""
        template = SAY[self.say]
        return i18n.catalogue(lang).get(i18n.norm(template), template).format(**self.values)


def _some(n: int, key: str, **values) -> tuple[str, dict]:
    return (f"{key}_1", values) if n == 1 else (f"{key}_n", {"n": n, **values})


def _course_target(row, course) -> bool:
    return re.match(rf"course:{course.id}(?!\d)", row.target or "") is not None


def _partial_id(row) -> int | None:
    found = re.search(r"partial:(\d+)", row.target or "")
    return int(found[1]) if found else None


def _when(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%d/%m/%Y %H:%M")


def _content(row, detail) -> Event:
    operation, verified = str(detail.get("operation") or ""), detail.get("verified") or {}
    name, added = verified.get("name") or detail.get("name") or "", verified.get("added_questions")
    if operation == "remove_many":
        say = "remove_many_text" if verified.get("text") else operation
        values = {"n": verified.get("activities") or 0, "tabs": verified.get("tabs") or 0}
    elif operation == "remove" and verified.get("text"):
        say, values = "remove_text", {}
    elif operation in ("hide", "show", "rename", "move"):
        count = int(verified.get("count") or 1)
        say = operation if count == 1 else f"{operation}_n"
        values = {"n": count, "name": name, "was": verified.get("was") or "", "tab": verified.get("tab") or ""}
    elif operation == "edit_quiz" and added:
        say, values = _some(int(added), "edit_quiz", name=name)
    else:
        say, values = operation if operation in SAY else "created", {"name": name}
    job = detail.get("job") or detail.get("job_id")
    return Event(row.created_at, CONTENT, say, values, job, href=f"/workspace/content?proposal={job}" if job else "")


def _tell(sess, course, row, detail, partials, starts) -> list[Event]:
    """What one audit row says happened to this course: usually one event, none when it isn't this course's."""
    action = row.action

    def one(kind, say, state="done", href="", **values):
        return [Event(row.created_at, kind, say, values, detail.get("job_id") or detail.get("job"), state, href)]

    if action == "content_apply_verified":
        return [_content(row, detail)] if detail.get("course_id") == course.id else []
    if action == "activity_restore_verified":
        return one(CONTENT, "restored_quiz", name=detail.get("name") or "") if _same_job_course(sess, detail, course) else []
    if action == "activity_mapping_changed":
        if row.target != str(course.id):
            return []
        names = [str(change.get("name")) for change in detail.get("changes") or []]
        listed = ", ".join(f"“{name}”" for name in names[:8])
        return (one(GRADES, "mapping_more", names=listed, n=len(names) - 8) if len(names) > 8 else
                one(GRADES, "mapping", names=listed))
    if action in ("recovery.prepare", "recovery.open"):
        if row.target != str(course.id) or (action == "recovery.open" and not detail.get("ok")):
            return []
        return (one(GRADES, "recovery", period=partials.get(detail.get("partial_id"), "?"))
                if action == "recovery.prepare" else one(DATES, "recovery_open"))
    if action in ("curve_override", "extra_credit"):
        partial = partials.get(_partial_id(row))
        found = re.match(r"student:(\d+)", row.target or "")
        student = sess.get(Student, int(found[1])) if found else None
        if partial is None or student is None:
            return []
        if action == "curve_override":
            return one(GRADES, "by_hand", student=student.full_name, period=partial, grade=detail.get("final"))
        return one(GRADES, "extra", student=student.full_name, period=partial, points=detail.get("extra"))
    if action in ("sega_save_verified", "sega_save_unknown"):
        owned = (detail["course_id"] == course.id if detail.get("course_id") else
                 (row.target or "").startswith(f"group:{course.group_code} ") and starts and row.created_at.date() >= starts)
        evaluation = (row.target or "").partition("eval:")[2]
        return [] if not owned else (one(SEGA, "sega", evaluation=evaluation) if action == "sega_save_verified" else
                                     one(SEGA, "sega_unknown", "review", evaluation=evaluation))
    if not _course_target(row, course):
        return []
    if action in ("work_scheduled", "work_unscheduled"):
        out = []
        for item in detail.get("items") or []:
            say = ("plan_" if action == "work_scheduled" else "unplan_") + item["kind"]
            say += "_sega" if say == "plan_period" and item.get("sega") else ""
            values = {"name": item["name"], "base": item.get("base"), "when": _when(item["due"]) if item.get("due") else ""}
            out.append(Event(row.created_at, SCHEDULE, say, values, detail.get("job"), href="/scheduled"))
        return out
    if action in ("compute_partial", "curve_auto", "curve_clear", "grade_weights_saved"):
        return one(GRADES, {"compute_partial": "computed", "curve_auto": "curve", "curve_clear": "curve_off",
                            "grade_weights_saved": "weights"}[action], period=partials.get(_partial_id(row), "?"))
    if action in ("moodle_auto_grade_verified", "moodle_assignment_zero_batch"):
        found = re.search(r"activity:(\d+)", row.target or "")
        activity = sess.get(Activity, int(found[1])) if found else None
        auto = action == "moodle_auto_grade_verified"
        count = detail.get("saved") if auto else detail.get("verified_count")
        if not count:
            return []
        say, values = _some(int(count), "graded" if auto else "zeros", name=activity.name if activity else "?")
        return one(GRADES, say, href=f"/grader?job_id={detail['job_id']}" if auto and detail.get("job_id") else "", **values)
    if action == "coursebuild_publish_section":
        return one(CONTENT, "home_published") if detail.get("ok") and detail.get("section") == 0 else []
    if action == "passing_grade_saved":
        return one(GRADES, "passing", href="/overview", before=detail.get("before") or "?", grade=detail.get("grade") or "?")
    if action == "student_dates_written":
        done = [Event(row.created_at, DATES, "own_dates_1" if count == 1 else "own_dates_n", {"name": name, "n": count},
                      detail.get("job"), "done", "") for name, count in detail.get("activities") or []]
        return done or one(DATES, "own_dates_failed", "failed")
    if action == "missing_work_written":
        say = "moodle_zeros_failed" if not detail.get("ok") else "moodle_zeros" if detail.get("count") else "moodle_blanks"
        return one(GRADES, say, "done" if detail.get("ok") else "failed", period=detail.get("period") or "?")
    if action == "late_work_opened":
        return one(DATES, "late_opened", href="/scheduled", name=detail.get("activity") or "?")
    if action == "course_backup":
        return one(BACKUPS, "backup", href="/transfer") if detail.get("ok") else []
    if action == "course_restore":
        return one(BACKUPS, "restore") if detail.get("ok") else one(BACKUPS, "restore_failed", "failed")
    return one(CONTENT, "home_saved") if action == "course_hub_saved" else one(GRADES, "category")


def _same_job_course(sess, detail, course) -> bool:
    job = sess.get(JobRequest, detail.get("job") or 0)
    return bool(job) and json.loads(job.params_json or "{}").get("target") == course.id


ACTIONS = ("content_apply_verified", "activity_mapping_changed", "curve_override", "extra_credit", "sega_save_verified",
           "sega_save_unknown", "compute_partial", "curve_auto", "curve_clear", "grade_weights_saved",
           "moodle_auto_grade_verified", "moodle_assignment_zero_batch", "coursebuild_publish_section",
           "recovery.prepare", "recovery.open", "activity_restore_verified", "course_hub_saved",
           "grade_category_created", "course_restore", "course_backup", "work_scheduled", "work_unscheduled",
           "late_work_opened", "passing_grade_saved", "student_dates_written",
           "missing_work_written")


def _message(when, job_id, params: dict, result: dict) -> Event:
    """What Moodle confirmed of one send, never what was asked for."""
    asked, sent = len(params.get("recipients") or []), len(result.get("receipts") or {})
    if result.get("delivery_unknown"):
        return Event(when, MESSAGES, "sent_unknown", {"asked": asked, "n": sent}, job_id, "review")
    if sent < asked:
        return (Event(when, MESSAGES, "sent_some", {"n": sent, "asked": asked}, job_id, "review") if sent else
                Event(when, MESSAGES, "sent_none", {"asked": asked}, job_id, "failed"))
    return Event(when, MESSAGES, *_some(sent, "sent"), job_id)


def _finished_jobs(sess, course, since) -> list[Event]:
    """Finished jobs whose own row is the record: dates written in Moodle, Gradebook imports and messages.

    A date job with one refused activity ends as failed though the others were written, so failed ones count too.
    """
    told = []
    for job in sess.exec(select(JobRequest).where(
            JobRequest.kind.in_(("course_dates", "gradebook_import", "course_message")),
            JobRequest.status.in_(("done", "failed")), JobRequest.created_at >= since)):
        params, result = json.loads(job.params_json or "{}"), json.loads(job.result_json or "{}")
        if (params.get("course_id") if job.kind == "course_message" else params.get("target")) != course.id:
            continue
        when = job.finished_at or job.created_at
        if job.kind == "course_message":
            told.append(_message(when, job.id, params, result))
        elif result.get("dry_run"):
            continue
        elif job.kind == "gradebook_import":
            if job.status == "done":
                told.append(Event(when, GRADES, "gradebook", {}, job.id))
        elif result.get("written"):
            say, values = _some(int(result["written"]), "dates")
            if result.get("failed"):
                say, values = f"{say}_failed", values | {"failed": result["failed"]}
            told.append(Event(when, DATES, say, values, job.id, "review" if result.get("failed") else "done",
                              f"/cronograma?job_id={job.id}" if params.get("action") == "schedule" else ""))
    # The Messages page's older sender keeps its own rows.
    for batch in sess.exec(select(MessageBatch).where(MessageBatch.course_id == course.id, MessageBatch.ok == True,  # noqa: E712
                                                      MessageBatch.only_me == False, MessageBatch.sent_at >= since)):  # noqa: E712
        told.append(Event(batch.sent_at, MESSAGES, *_some(batch.recipient_count, "sent")))
    return told


def events(sess, course: Course, days: int, *, now: datetime | None = None) -> list[Event]:
    """What MUS+AI changed in this course, newest first."""
    since = (now or datetime.utcnow()) - timedelta(days=max(1, min(int(days), MAX_DAYS)))
    partials = {p.id: p.name for p in sess.exec(select(Partial).where(Partial.course_id == course.id))}
    semester = sess.get(Semester, course.semester_id) if course.semester_id else None
    told = _finished_jobs(sess, course, since)
    for row in sess.exec(select(AuditLog).where(AuditLog.action.in_(ACTIONS), AuditLog.dry_run == False,  # noqa: E712
                                                AuditLog.created_at >= since)):
        told += _tell(sess, course, row, json.loads(row.detail_json or "{}"), partials, semester and semester.starts_on)
    return sorted(told, key=lambda event: event.when, reverse=True)


def changes(sess, course: Course, days: int, *, now: datetime | None = None) -> list[tuple[datetime, str]]:
    """`(UTC time, what changed)` for this course, newest first: what the chat answers from."""
    return [(event.when, event.text()) for event in events(sess, course, days, now=now)]


def stopped(sess, course: Course, owner: str, days: int, *, now: datetime | None = None) -> list[Event]:
    """Approved or scheduled work that did not finish, and scheduled grading that did, newest first."""
    since = (now or datetime.utcnow()) - timedelta(days=max(1, min(int(days), MAX_DAYS)))
    told = []
    for run in sess.exec(select(ScheduledGradingRun).where(
            ScheduledGradingRun.course_id == course.id, ScheduledGradingRun.state.in_(("done", "needs_review")),
            ScheduledGradingRun.due_at >= since)):
        from musai.coursedates.scheduled_grading import activity_cmid

        cmid = activity_cmid(run.phase)
        activity = sess.exec(select(Activity).where(Activity.course_id == course.id,
                                                    Activity.moodle_cmid == cmid)).first() if cmid else None
        partial, job = sess.get(Partial, run.partial_id), sess.get(JobRequest, run.job_id) if run.job_id else None
        name = activity.name if activity else partial.name if partial else "?"
        done = run.state == "done"
        told.append(Event((job and job.finished_at) or run.due_at, SCHEDULE,
                          ("ran_" if done else "review_") + ("activity" if activity else "period"), {"name": name},
                          run.job_id, "done" if done else "review",
                          f"/grader?job_id={run.job_id}" if run.job_id else "/scheduled"))
    for window in sess.exec(select(LateActivityWindow).where(
            LateActivityWindow.course_id == course.id, LateActivityWindow.closes_at >= since,
            LateActivityWindow.closes_at <= (now or datetime.utcnow()), LateActivityWindow.state.in_(("waiting", "expired")))):
        activity = sess.get(Activity, window.activity_id)
        told.append(Event(window.closes_at, SCHEDULE, "late_missed", {"name": activity.name if activity else "?"},
                          None, "review", "/scheduled"))
    for job in sess.exec(select(JobRequest).where(
            JobRequest.requested_by == owner, JobRequest.status == "failed", JobRequest.created_at >= since,
            JobRequest.kind.in_(("content_assistant", "course_backup", "activity_grading_queue")))):
        params, result = json.loads(job.params_json or "{}"), json.loads(job.result_json or "{}")
        if params.get("target") != course.id or result.get("paused") or params.get("scheduled"):
            continue
        when = job.finished_at or job.created_at
        if job.kind == "course_backup":
            told.append(Event(when, BACKUPS, "stopped_backup", {}, job.id, "failed", "/transfer"))
        elif job.kind == "activity_grading_queue":
            if params.get("live_grading"):
                told.append(Event(when, GRADES, "stopped_grading", {}, job.id, "failed", f"/grader?job_id={job.id}"))
        elif result.get("decision") in ("approve", "auto"):
            request = " ".join(str(params.get("prompt") or "").split())
            told.append(Event(when, CONTENT, "stopped", {"request": request[:110] + "…" * (len(request) > 110)}, job.id,
                              "failed", f"/workspace/content?proposal={job.id}"))
    return sorted(told, key=lambda event: event.when, reverse=True)


def together(told: list[Event]) -> list[Event]:
    """The same events with one grading run's activities under one line, so 20 activities are not 20 lines."""
    runs: dict[int, list[Event]] = {}
    for event in told:
        if event.job and event.say in ("graded_1", "graded_n"):
            runs.setdefault(event.job, []).append(event)
    out, seen = [], set()
    for event in told:
        inside = runs.get(event.job) if event.say in ("graded_1", "graded_n") and event.job else None
        if inside is None or len(inside) < 3:
            out.append(event)
        elif event.job not in seen:
            seen.add(event.job)
            out.append(Event(event.when, GRADES, "graded_many", {"n": len(inside)}, event.job, href=event.href, inside=inside))
    return out
