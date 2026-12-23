"""The three-tab workspace (December 22, 2026): the menu, Settings > Tabs, Scheduled and History."""
import re
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, select

from musai import audit, jobs, workspace_tabs
from musai.assistant import course_history
from musai.coursedates import editor, late_windows, store, upcoming
from musai.db import engine
from musai.models import (Activity, AppSetting, AuditLog, Course, JobRequest, LateActivityWindow, Partial, Professor,
                          ScheduledGradingRun)
from musai.web.app import app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_work
from tests.test_dates_editor import _course

SOON = timedelta(days=3)
SECRET = "Quiz <b>1</b> & more"


@pytest.fixture
def work(my_course, sign_in):
    """A course with a saved plan that grades Partial 1 and one activity, and accepts late work."""
    client, professor, course, assignment = _course(my_course, sign_in)
    now = datetime.utcnow().replace(microsecond=0)
    with Session(engine, expire_on_commit=False) as sess:
        plan = editor.parse({"starts": "2096-09-01", "ends": "2096-12-14", "term": "semester", "exam_days": "7",
                             "late_enabled": "yes", "late_duration": "2", "late_unit": "day", "late_base": "80"},
                            editor.definitions(sess, course)[0])
        plan = editor.Schedule.model_validate(plan.model_copy(update={
            "scheduled_grading": True, "graded_activities": {"11": {"period": "PARCIAL 1"}}}).model_dump())
        store.save_settings(sess, course.id, date_editor=plan.model_dump(mode="json"))
        for row in sess.exec(select(AppSetting).where(AppSetting.key.startswith("tabs:"))):
            sess.delete(row)

        def run(phase, **more):
            row = ScheduledGradingRun(**{
                "course_id": course.id, "partial_id": assignment.partial_id, "professor_id": professor.id, "phase": phase,
                "due_at": now + SOON, "original_deadline": now + SOON,
                "scope": {"activities": [[assignment.id, "11", "assign", "draft"]]}, **more})
            sess.add(row)
            sess.flush()
            return row.id

        ids = {"original": run("original", auto_sega=True), "extension": run("extension", due_at=now + 2 * SOON),
               "activity": run("activity:11", due_at=now + 3 * SOON)}
        sess.add(LateActivityWindow(activity_id=assignment.id, course_id=course.id, professor_id=professor.id, job_id=1,
                                    scope={"period": assignment.partial_id, "cmid": "11"}, due_at=now + SOON,
                                    closes_at=now + 2 * SOON, base=80, check_at=now + SOON))
        sess.commit()
    return client, professor, course, assignment, ids


def _tasks(professor, course=None):
    with Session(engine) as sess:
        return [(task.kind, task.state) for task in upcoming.tasks(sess, professor, course)]


def _states(course):
    with Session(engine) as sess:
        runs = sess.exec(select(ScheduledGradingRun).where(ScheduledGradingRun.course_id == course.id)).all()
        late = sess.exec(select(LateActivityWindow).where(LateActivityWindow.course_id == course.id)).all()
        return {run.phase: run.state for run in runs} | {"late": late[0].state if late else None}


def _plan(course):
    with Session(engine) as sess:
        return editor.Schedule.model_validate(store.load(sess, sess.get(Course, course.id))["date_editor"])


def _remove(client, professor, course, key, **more):
    form = {"task": key, "csrf": routes_work._csrf(professor.id, course.id), "confirmed": "yes", **more}
    return client.post(f"/courses/{course.id}/scheduled/remove", data=form)


def _menu(client, path):
    page = client.get(path)
    assert page.status_code == 200, path
    nav = page.text.split('<nav', 1)[1].split("</nav>", 1)[0]
    return re.findall(r'href="([^"]+)" class="menu-link', nav)


# ── the menu ──────────────────────────────────────────────────────────────────

def test_a_course_shows_three_tabs_until_the_professor_turns_on_more(work):
    client, professor, course, *_ = work
    base = f"/courses/{course.id}"
    three = [base, f"{base}/scheduled", f"{base}/history"]
    assert [link.rstrip("/") for link in _menu(client, f"{base}/scheduled")] == three
    # A hidden tab still opens from a link, and is in the menu while it is open.
    assert f"{base}/overview" in _menu(client, f"{base}/overview")
    assert f"{base}/overview" not in _menu(client, f"{base}/history")

    saved = client.post("/settings/tabs", data={"shown": ["dates", "gradebook", "not-a-tab"]})
    assert saved.status_code == 303
    page = client.get("/settings?tab=tabs").text
    assert [key for key in workspace_tabs.OPTIONAL
            if re.search(rf'value="{key}"\s+checked', page)] == ["dates", "gradebook"]
    assert [link.rstrip("/") for link in _menu(client, f"{base}/scheduled")] == [*three, f"{base}/cronograma",
                                                                               f"{base}/grades"]
    client.post("/settings/tabs", data={})
    assert len(_menu(client, f"{base}/scheduled")) == 3


def test_the_choice_belongs_to_one_professor(work):
    _client, professor, *_ = work
    with Session(engine) as sess:
        workspace_tabs.save(sess, professor.id, ["dates"], actor=professor.email)
        assert workspace_tabs.shown(sess, professor.id) == ("dates",)
        assert workspace_tabs.shown(sess, professor.id + 1000) == ()
        sess.add(AppSetting(key=f"tabs:{professor.id + 1000}", value="broken"))
        assert workspace_tabs.shown(sess, professor.id + 1000) == ()


def test_every_tab_has_its_own_color():
    keys = (*workspace_tabs.CORE, *workspace_tabs.OPTIONAL)
    hues = sorted(workspace_tabs.HUES[key] for key in keys if key != "content")  # the Assistant wears the logo's blue
    assert len(keys) == 11 and len(hues) == 10
    assert all(b - a >= 20 for a, b in zip(hues, hues[1:])) and hues[0] + 360 - hues[-1] >= 20
    assert set(course_history.HUES) == set(course_history.LABELS)


# ── Scheduled ─────────────────────────────────────────────────────────────────

def test_scheduled_lists_what_is_coming_soonest_first(work):
    client, professor, course, assignment, ids = work
    assert _tasks(professor, course) == [("late", "scheduled"), ("period", "scheduled"), ("late_grades", "scheduled"),
                                         ("activity", "scheduled")]
    page = client.get(f"/courses/{course.id}/scheduled").text
    assert page.count('class="task tone"') == 4
    assert "Then saves the grades in SEGA" in page and "Worth 80%" in page
    # "Change it" opens the chat with the request started after the #; the server never sees it.
    assert f'href="/courses/{course.id}#ask=About%20' in page
    only = client.get(f"/courses/{course.id}/scheduled?kind=activity").text
    assert only.count('class="task tone"') == 1 and "3 more with other filters." in only
    assert client.get(f"/courses/{course.id}/scheduled?everywhere=1&sort=last&kind=nonsense").status_code == 200


def test_a_run_that_needs_review_is_shown_for_two_weeks_and_cannot_be_canceled(work):
    client, professor, course, assignment, ids = work
    with Session(engine) as sess:
        run = sess.get(ScheduledGradingRun, ids["original"])
        run.state, run.due_at = "needs_review", datetime.utcnow() - timedelta(days=5)
        sess.commit()
    assert _tasks(professor, course)[0] == ("period", "review")
    assert "error=" in _remove(client, professor, course, f"run-{ids['original']}").headers["location"]
    assert _states(course)["original"] == "needs_review"
    with Session(engine) as sess:
        sess.get(ScheduledGradingRun, ids["original"]).due_at = datetime.utcnow() - timedelta(days=20)
        sess.commit()
    assert ("period", "review") not in _tasks(professor, course)


def test_canceling_a_period_changes_the_plan_too_so_it_does_not_come_back(work):
    client, professor, course, assignment, ids = work
    done = _remove(client, professor, course, f"run-{ids['original']}")
    assert done.status_code == 303 and "removed=" in done.headers["location"]
    states = _states(course)
    assert states["original"] == states["extension"] == "cancelled"
    assert states["activity:11"] == "scheduled" and states["late"] == "waiting"
    plan = _plan(course)
    assert "PARCIAL 1" not in (plan.grading_periods if plan.grading_periods is not None else ["PARCIAL 1"])
    assert "11" in plan.graded_activities
    with Session(engine) as sess:
        row = sess.exec(select(AuditLog).where(AuditLog.action == "work_unscheduled",
                                               AuditLog.target == f"course:{course.id}")).one()
        assert not row.dry_run
        told = course_history.changes(sess, sess.get(Course, course.id), 1)
    assert [text for _when, text in told] == ["Took the grading of Parcial 1 off the schedule"]


def test_canceling_one_activity_leaves_the_rest(work):
    client, professor, course, assignment, ids = work
    _remove(client, professor, course, f"run-{ids['activity']}")
    states = _states(course)
    assert states["activity:11"] == "cancelled" and states["original"] == "scheduled"
    plan = _plan(course)
    assert not plan.graded_activities and plan.scheduled_grading


def test_canceling_late_work_turns_it_off_for_that_period_with_its_grading(work):
    client, professor, course, assignment, ids = work
    _remove(client, professor, course, f"late-{assignment.partial_id}")
    states = _states(course)
    assert states["late"] == states["extension"] == "cancelled" and states["original"] == "scheduled"
    assert not _plan(course).windows["PARCIAL 1"].late.enabled


def test_canceling_needs_the_second_confirmation_the_token_and_the_owner(work):
    client, professor, course, assignment, ids = work
    key = f"run-{ids['original']}"
    assert _remove(client, professor, course, key, confirmed="").status_code == 409
    assert _remove(client, professor, course, key, csrf="wrong").status_code == 403
    assert "error=" in _remove(client, professor, course, "run-999999").headers["location"]
    assert "error=" in _remove(client, professor, course, "something").headers["location"]
    with Session(engine, expire_on_commit=False) as sess:
        other = Professor(email="other-tabs@uach.mx", full_name="Someone else")
        sess.add(other)
        sess.flush()
        theirs = Course(professor_id=other.id, semester_id=course.semester_id, subject="Theirs", group_code="X", level=1)
        sess.add(theirs)
        sess.commit()
        assert upcoming.remove(sess, other, theirs, key)[0] == upcoming.GONE
        assert upcoming.tasks(sess, other) == []
    for path in ("scheduled", "history"):
        assert client.get(f"/courses/{theirs.id}/{path}").status_code == 404
    assert _states(course)["original"] == "scheduled"


def test_nothing_is_canceled_while_the_dates_are_being_changed(work, monkeypatch):
    client, professor, course, assignment, ids = work
    monkeypatch.setattr(jobs, "running_for", lambda *args, **kwargs: {"id": 1})
    with Session(engine) as sess:
        assert upcoming.remove(sess, professor, sess.get(Course, course.id), f"run-{ids['original']}")[0] == upcoming.BUSY
    assert _states(course)["original"] == "scheduled"


# ── History ───────────────────────────────────────────────────────────────────

def test_scheduling_is_written_down_only_when_it_changes(work):
    client, professor, course, assignment, ids = work
    with Session(engine) as sess:
        before = {ids["original"]: True, ids["extension"]: False, ids["activity"]: False}
        upcoming.record_changes(sess, course.id, 999_999, before, actor=professor.email)
        sess.commit()
        assert not course_history.changes(sess, sess.get(Course, course.id), 1)
        # The same run starts saving to SEGA, one is taken off, and late work was armed by this job.
        before = {ids["original"]: False, ids["extension"]: False, ids["activity"]: False}
        sess.get(ScheduledGradingRun, ids["activity"]).state = "cancelled"
        upcoming.record_changes(sess, course.id, 1, before, actor=professor.email)
        sess.commit()
        told = " | ".join(text for _when, text in course_history.changes(sess, sess.get(Course, course.id), 1))
    assert "Scheduled the grading of Parcial 1 for" in told and "then saving it in SEGA" in told
    assert "Scheduled late work in Parcial 1 until" in told and "worth 80%" in told
    assert "Took the grading of “Short essay” off the schedule" in told
    assert "late work for" not in told  # the extension run did not change


def test_history_shows_changes_by_day_in_both_languages_and_escapes_names(work):
    client, professor, course, assignment, _ids = work
    with Session(engine) as sess:
        def row(action, target, detail, days):
            made = audit.log(sess, action, actor=professor.email, target=target, dry_run=False, detail=detail)
            made.created_at = datetime.utcnow() - timedelta(days=days)
            sess.add(made)

        row("content_apply_verified", "117", {"course_id": course.id, "operation": "quiz", "verified": {"name": SECRET}}, 0)
        for _ in range(4):
            row("moodle_auto_grade_verified", f"course:{course.id} activity:{assignment.id}", {"saved": 5, "job_id": 41}, 3)
        row("course_restore", f"course:{course.id} idc:117", {"ok": False}, 40)
        sess.commit()
    page = client.get(f"/courses/{course.id}/history").text
    assert "Created the quiz “Quiz &lt;b&gt;1&lt;/b&gt; &amp; more”" in page and "<b>1</b>" not in page
    assert "Graded 4 activities and saved their grades in Moodle" in page and page.count("Saved 5 grades") == 4
    assert "restore a backup" not in page
    older = client.get(f"/courses/{course.id}/history?days=90&kind=backups").text
    assert "Tried to restore a backup" in older and "Did not finish" in older and "Created the quiz" not in older
    client.get("/lang/es")
    spanish = client.get(f"/courses/{course.id}/history").text
    client.get("/lang/en")
    assert "Se creó el cuestionario «Quiz &lt;b&gt;1&lt;/b&gt; &amp; more»" in spanish


def test_history_tells_what_did_not_finish_and_what_ran_on_schedule(work):
    client, professor, course, assignment, ids = work
    with Session(engine) as sess:
        sess.get(ScheduledGradingRun, ids["original"]).state = "done"
        sess.get(ScheduledGradingRun, ids["activity"]).state = "needs_review"
        for decision, prompt in (("approve", "Make a quiz about food"), ("reject", "Never approved")):
            sess.add(JobRequest(kind="content_assistant", status="failed", requested_by=professor.email,
                                params_json=f'{{"target": {course.id}, "prompt": "{prompt}"}}',
                                result_json=f'{{"decision": "{decision}"}}'))
        sess.commit()
        told = {event.text(): event.state for event in
                course_history.stopped(sess, sess.get(Course, course.id), professor.email, 30)}
    assert told == {"Graded Parcial 1 on its own, as scheduled": "done",
                    "The scheduled grading of “Short essay” needs your review": "review",
                    "This request did not finish: “Make a quiz about food”": "failed"}


def test_the_chat_opens_with_the_request_in_its_box_and_never_sends_it():
    from musai.i18n.audit import TEMPLATES

    source = (TEMPLATES / "content_assistant.html").read_text(encoding="utf-8")
    asked = source.split("const asked =", 1)[1].split("document.addEventListener", 1)[0]
    assert "fillPrompt(asked)" in asked and "requestSubmit" not in asked


def test_late_work_already_open_stays_in_the_list_without_a_cancel(work):
    client, professor, course, assignment, _ids = work
    with Session(engine) as sess:
        window = sess.get(LateActivityWindow, assignment.id)
        window.state, window.due_at = "open", datetime.utcnow() - timedelta(hours=1)
        window.scope = {**window.scope, "opens": late_windows._local(window.due_at).isoformat()}
        sess.commit()
    assert _tasks(professor, course)[0] == ("late", "open")
    assert "Open now, until" in client.get(f"/courses/{course.id}/scheduled?kind=late").text
    assert "error=" in _remove(client, professor, course, f"late-{assignment.partial_id}").headers["location"]
