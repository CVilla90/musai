""" "What did I change last week?" (the finish-line plan's item E): the course's own verified changes, and only those."""
import json
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, update

from musai import audit
from musai.assistant import course_history, course_reader
from musai.db import engine
from musai.models import AuditLog, Course, JobRequest, Partial
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)

NOW = datetime.utcnow()


@pytest.fixture
def history(weighted_course):  # noqa: F811
    _client, course_id, period, activities, _token = weighted_course
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        course.group_code = f"HIST-{course_id}"
        sess.add(course)
        # SQLite gives a deleted test course's id to the next one: what other tests did with it is old news here.
        sess.exec(update(AuditLog).values(created_at=NOW - timedelta(days=4000)))
        sess.commit()

        def add(action, target, detail=None, *, dry_run=False, days_ago=0):
            row = audit.log(sess, action, actor="professor@uach.mx", target=target, dry_run=dry_run, detail=detail)
            row.created_at = NOW - timedelta(days=days_ago, seconds=1)
            sess.add(row)
            sess.commit()

        yield sess, course, period, activities, add


def _told(sess, course, days=7):
    return [what for _when, what in course_history.changes(sess, course, days)]


def test_changes_are_told_in_plain_words(history):
    sess, course, period, activities, add = history
    add("content_apply_verified", "162", {"course_id": course.id, "operation": "quiz", "verified": {"name": "Quiz 1"}})
    add("content_apply_verified", "162", {"course_id": course.id, "operation": "remove_quiz", "verified": {"name": "Old quiz"}})
    add("content_apply_verified", "162", {"course_id": course.id, "operation": "edit_quiz",
                                          "verified": {"name": "Quiz 1", "added_questions": 2}})
    add("content_apply_verified", "162", {"course_id": course.id, "operation": "remove_many",
                                          "verified": {"activities": 13, "tabs": 2}})
    add("compute_partial", f"course:{course.id} partial:{period}", {"students": 3})
    add("moodle_auto_grade_verified", f"course:{course.id} activity:{activities[0]}", {"saved": 4})
    add("sega_save_verified", f"group:{course.group_code} eval:PARCIAL 1", {"course_id": course.id})
    assert set(_told(sess, course)) == {
        "Created the quiz “Quiz 1”", "Removed the quiz “Old quiz”",
        "Deleted from Moodle: 13 activities, 2 tabs", "Edited the quiz “Quiz 1” and added 2 questions",
        "Calculated the grades of Partial 1", "Saved 4 grades in Moodle for “Project”", "Saved the PARCIAL 1 grades in SEGA, verified"}


def test_checks_attempts_and_other_courses_are_never_told(history):
    sess, course, period, _activities, add = history
    other = course.id * 10 + 1  # "course:18" must not match "course:181"
    add("content_apply_attempt", "162", {"course_id": course.id, "operation": "quiz", "name": "Not verified"})
    add("sega_dryrun_live", f"group:{course.group_code} eval:PARCIAL 1", {}, dry_run=True)
    add("course_restore", f"course:{course.id} idc:162", {"ok": True}, dry_run=True)
    add("content_apply_verified", "162", {"course_id": other, "operation": "quiz", "verified": {"name": "Theirs"}})
    add("compute_partial", f"course:{other} partial:{period}", {})
    add("sega_save_verified", f"group:{course.group_code} eval:PARCIAL 1", {"course_id": other})
    add("curve_override", "student:1 partial:99999999", {"final": 9})
    add("moodle_auto_grade_verified", f"course:{course.id} activity:1", {"saved": 0})
    assert _told(sess, course) == []


def test_a_result_that_was_not_confirmed_is_never_told_as_done(history):
    sess, course, _period, _activities, add = history
    add("course_restore", f"course:{course.id} idc:162", {"ok": False})
    add("sega_save_unknown", f"group:{course.group_code} eval:PARCIAL 1", {"course_id": course.id})
    assert sorted(_told(sess, course)) == [
        "Tried to restore a backup into the course; it did not finish",
        "Tried to save the PARCIAL 1 grades in SEGA; MUS+AI could not verify the result"]


def test_the_window_the_order_and_finished_date_jobs(history):
    sess, course, _period, _activities, add = history
    add("course_hub_saved", f"course:{course.id}", days_ago=2)
    add("course_backup", f"course:{course.id} idc:162", {"ok": True}, days_ago=20)
    for target, result in ((course.id, '{"ok": true, "written": 5, "dry_run": false}'),
                           (course.id, '{"ok": true, "written": 3, "dry_run": true}'),
                           (course.id + 5000, '{"ok": true, "written": 9}')):
        sess.add(JobRequest(kind="course_dates", status="done", requested_by="professor@uach.mx", created_at=NOW,
                            finished_at=NOW, params_json=f'{{"target": {target}}}', result_json=result))
    sess.commit()
    assert _told(sess, course) == ["Changed the dates of 5 activities in Moodle", "Changed the home page"]
    assert _told(sess, course, 30)[-1] == "Backed up the course"


def _job(sess, kind, status, params, result):
    sess.add(JobRequest(kind=kind, status=status, requested_by="professor@uach.mx", created_at=NOW, finished_at=NOW,
                        params_json=json.dumps(params), result_json=json.dumps(result)))
    sess.commit()


@pytest.mark.parametrize(("status", "result", "told"), [
    ("done", {"receipts": {"1": 5, "2": 6}}, "Sent a Moodle message to 2 students"),
    ("failed", {"receipts": {"1": 5}}, "Sent a Moodle message to 1 of 2 students"),
    ("failed", {"error": "Sign-in failed.", "delivery_unknown": False}, "A Moodle message was not sent (students: 2)"),
    ("failed", {"delivery_unknown": True},
     "Tried to send a Moodle message (students: 2); Moodle confirmed 0, the rest are unknown")])
def test_a_message_says_what_moodle_confirmed_not_what_was_approved(history, status, result, told):
    sess, course, _period, _activities, add = history
    add("course_message_sent", f"course:{course.id}", {"recipients": 2})  # written when the send starts
    _job(sess, "course_message", status, {"course_id": course.id, "recipients": [{}, {}]}, result)
    assert _told(sess, course) == [told]


def test_a_date_change_with_one_refused_activity_is_still_told(history):
    sess, course, _period, _activities, _add = history
    _job(sess, "course_dates", "failed", {"target": course.id}, {"ok": False, "written": 19, "failed": 1})
    _job(sess, "course_dates", "failed", {"target": course.id}, {"ok": False, "written": 0, "failed": 20})
    _job(sess, "gradebook_import", "failed", {"target": course.id}, {"ok": False})
    assert _told(sess, course) == ["Changed the dates of 19 activities in Moodle; 1 could not be changed"]


def test_the_chat_tool_gives_campus_times_and_its_limits(history):
    sess, course, _period, _activities, add = history
    for _ in range(course_history.LISTED + 3):
        add("course_hub_saved", f"course:{course.id}")
    tool = {t.__name__: t for t in course_reader.course_tools(course.id, lambda: ({}, 0))}["course_changes"]
    told = tool(days=7)
    assert told["count"] == course_history.LISTED + 3 and len(told["changes"]) == course_history.LISTED
    assert "truncated" in told and "by hand" in told["note"]
    assert told["changes"][0]["when"].rsplit(" ", 1)[0] in {
        (NOW - timedelta(hours=h)).strftime("%A %Y-%m-%d") for h in (6, 7)}
    assert tool(days=100000)["days"] == course_history.MAX_DAYS
