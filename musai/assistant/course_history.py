"""What MUS+AI changed in one course, for "what did I change last week?" (the finish-line plan's item E).

Read from the audit log, plus the finished date, Gradebook and message jobs, whose own row says what Moodle
confirmed. Only actions on
the list below are told: real changes MUS+AI verified, never dry runs, checks or attempts. A change made by hand
in Moodle or SEGA leaves no record here, and the answer says so.

Each action says how its row names the course. Old rows name some targets by Moodle id alone, which two Moodle
spaces can share, so a row that can't be tied to this one course is left out rather than guessed.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from sqlmodel import select

from musai.models import Activity, AuditLog, Course, JobRequest, MessageBatch, Partial, Semester, Student

MAX_DAYS = 200
LISTED = 60

_CONTENT = {
    "remove": "Removed", "remove_quiz": "Removed the quiz", "hide": "Hid", "show": "Showed", "edit_quiz": "Edited the quiz",
    "move_quiz": "Moved the quiz", "rename_tab": "Renamed a tab to", "section": "Created the tab",
    "backup_activity": "Made a backup of the activity", "format": "Changed the course format",
}
_FIXED = {
    "activity_restore_verified": "Restored the quiz",
    "course_hub_saved": "Changed the home page",
    "grade_category_created": "Created a grade category",
    "course_restore": "Restored a backup into the course, replacing its content",
    "course_backup": "Backed up the course",
}


def _course_target(row, course) -> bool:
    return re.match(rf"course:{course.id}(?!\d)", row.target or "") is not None


def _partial_id(row) -> int | None:
    found = re.search(r"partial:(\d+)", row.target or "")
    return int(found[1]) if found else None


def _tell(sess, course, row, detail, partials, starts) -> str | None:
    """One audit row in plain words, or None when it isn't a change to this course."""
    action = row.action
    if action == "content_apply_verified":
        if detail.get("course_id") != course.id:
            return None
        name = (detail.get("verified") or {}).get("name") or detail.get("name") or ""
        operation = str(detail.get("operation") or "")
        verb = _CONTENT.get(operation) or f"Created the {'homework' if operation == 'assignment' else operation}"
        added = (detail.get("verified") or {}).get("added_questions")
        return f"{verb} “{name}”" + (f", adding {added} question(s)" if added else "") if name else verb
    if action == "activity_restore_verified":
        return None if not _same_job_course(sess, detail, course) else f"{_FIXED[action]} “{detail.get('name') or ''}”"
    if action == "activity_mapping_changed":
        if row.target != str(course.id):
            return None
        names = [str(change.get("name")) for change in detail.get("changes") or []]
        return "Changed the period or category of " + ", ".join(f"“{name}”" for name in names[:8]) + (
            f" and {len(names) - 8} more" if len(names) > 8 else "")
    if action in ("recovery.prepare", "recovery.open"):
        if row.target != str(course.id) or (action == "recovery.open" and not detail.get("ok")):
            return None
        partial = partials.get(detail.get("partial_id"), "a period")
        return (f"Prepared a recovery window for {partial}, keeping its original grades" if action == "recovery.prepare"
                else "Opened the recovery window in Moodle")
    if action in ("curve_override", "extra_credit"):
        partial = partials.get(_partial_id(row))
        found = re.match(r"student:(\d+)", row.target or "")
        student = sess.get(Student, int(found[1])) if found else None
        if partial is None or student is None:
            return None
        if action == "curve_override":
            return f"Set {student.full_name}'s {partial} grade by hand to {detail.get('final')}"
        return f"Gave {student.full_name} {detail.get('extra')} extra credit in {partial}"
    if action in ("sega_save_verified", "sega_save_unknown"):
        owned = (detail["course_id"] == course.id if detail.get("course_id") else
                 (row.target or "").startswith(f"group:{course.group_code} ") and starts and row.created_at.date() >= starts)
        if not owned:
            return None
        evaluation = (row.target or "").partition("eval:")[2]
        return (f"Saved {evaluation} grades to SEGA, verified" if action == "sega_save_verified" else
                f"Tried to save {evaluation} grades to SEGA; MUS+AI could not verify the result")
    if not _course_target(row, course):
        return None
    if action in ("compute_partial", "curve_auto", "curve_clear", "grade_weights_saved"):
        partial = partials.get(_partial_id(row), "a period")
        return {"compute_partial": f"Computed {partial}", "curve_auto": f"Applied the curve to {partial}",
                "curve_clear": f"Removed the curve and manual grades from {partial}",
                "grade_weights_saved": f"Changed the category weights of {partial}"}[action]
    if action in ("moodle_auto_grade_verified", "moodle_assignment_zero_batch"):
        found = re.search(r"activity:(\d+)", row.target or "")
        activity = sess.get(Activity, int(found[1])) if found else None
        name = activity.name if activity else "an activity"
        count = detail.get("saved") if action == "moodle_auto_grade_verified" else detail.get("verified_count")
        if not count:
            return None
        return (f"Saved {count} grade(s) in Moodle for “{name}”" if action == "moodle_auto_grade_verified" else
                f"Saved {count} zero(s) in Moodle for “{name}”")
    if action == "coursebuild_publish_section":
        return "Published the home page in Moodle" if detail.get("ok") and detail.get("section") == 0 else None
    if action == "course_backup":
        return _FIXED[action] if detail.get("ok") else None
    if action == "course_restore" and not detail.get("ok"):
        return "Tried to restore a backup into the course; it did not finish"
    return _FIXED[action]


def _same_job_course(sess, detail, course) -> bool:
    job = sess.get(JobRequest, detail.get("job") or 0)
    return bool(job) and json.loads(job.params_json or "{}").get("target") == course.id


ACTIONS = ("content_apply_verified", "activity_mapping_changed", "curve_override", "extra_credit", "sega_save_verified",
           "sega_save_unknown", "compute_partial", "curve_auto", "curve_clear", "grade_weights_saved",
           "moodle_auto_grade_verified", "moodle_assignment_zero_batch",
           "coursebuild_publish_section", "recovery.prepare", "recovery.open", *_FIXED)


def _message(params: dict, result: dict) -> str:
    """What Moodle confirmed of one send, never what was asked for."""
    asked, sent = len(params.get("recipients") or []), len(result.get("receipts") or {})
    if result.get("delivery_unknown"):
        return f"Tried to send a Moodle message to {asked} student(s); Moodle confirmed {sent}, the rest are unknown"
    if sent < asked:
        return (f"Sent a Moodle message to {sent} of {asked} student(s)" if sent else
                f"A Moodle message to {asked} student(s) was not sent")
    return f"Sent a Moodle message to {sent} student(s)"


def _finished_jobs(sess, course, since) -> list[tuple[datetime, str]]:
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
            told.append((when, _message(params, result)))
        elif result.get("dry_run"):
            continue
        elif job.kind == "gradebook_import":
            if job.status == "done":
                told.append((when, "Refreshed the Gradebook from Moodle"))
        elif result.get("written"):
            told.append((when, f"Changed the dates of {result['written']} activity(ies) in Moodle"
                         + (f"; {result['failed']} could not be changed" if result.get("failed") else "")))
    # The Messages page's older sender keeps its own rows.
    for batch in sess.exec(select(MessageBatch).where(MessageBatch.course_id == course.id, MessageBatch.ok == True,  # noqa: E712
                                                      MessageBatch.only_me == False, MessageBatch.sent_at >= since)):  # noqa: E712
        told.append((batch.sent_at, f"Sent a Moodle message to {batch.recipient_count} student(s)"))
    return told


def changes(sess, course: Course, days: int, *, now: datetime | None = None) -> list[tuple[datetime, str]]:
    """`(UTC time, what changed)` for this course, newest first."""
    since = (now or datetime.utcnow()) - timedelta(days=max(1, min(int(days), MAX_DAYS)))
    partials = {p.id: p.name for p in sess.exec(select(Partial).where(Partial.course_id == course.id))}
    semester = sess.get(Semester, course.semester_id) if course.semester_id else None
    told = _finished_jobs(sess, course, since)
    for row in sess.exec(select(AuditLog).where(AuditLog.action.in_(ACTIONS), AuditLog.dry_run == False,  # noqa: E712
                                                AuditLog.created_at >= since)):
        text = _tell(sess, course, row, json.loads(row.detail_json or "{}"), partials, semester and semester.starts_on)
        if text:
            told.append((row.created_at, text))
    return sorted(told, key=lambda item: item[0], reverse=True)
