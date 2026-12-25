from datetime import date, datetime
from html import unescape
import json
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai import activitymap, activitysync, special_exams
from musai.coursedates import store
from musai.db import engine
from musai.grading import (activity_grader, activity_submission, activity_submission_writer, assignment_drafts,
                           automatic, methods, queue, quiz_drafts, quiz_writer, status, videos)
from musai.grading.ingest import ingest_gradebook
from musai.mapping import sega_group_code
from musai.models import (Activity, ActivityGradingOverride, ActivityUnassigned, Course, CourseSchedule,
                          Enrollment, Grade, Partial, PartialGrade, Professor, SegaExamSnapshot, Semester, Student)
from musai.web.app import app
from musai.web import activity_views, routes_content, routes_course, routes_grader


@pytest.fixture
def course_queue(sign_in):
    with Session(engine, expire_on_commit=False) as sess:
        professor = Professor(email=f"grading-queue-{uuid4().hex}@uach.mx", full_name="Synthetic Professor")
        term = Semester(name="2097-1", starts_on=date(2097, 1, 1), ends_on=date(2097, 6, 30))
        sess.add_all([professor, term])
        sess.flush()
        course = Course(professor_id=professor.id, semester_id=term.id, subject="Synthetic English",
                        level=1, group_code="QUEUE", moodle_course_id="1234", moodle_server="virtual3")
        sess.add(course)
        sess.flush()
        quiz = Activity(course_id=course.id, name="Examen Extraordinario 1", category="exam",
                        moodle_item_name="Examen Extraordinario 1", moodle_modname="quiz", moodle_cmid=81)
        auto = Activity(course_id=course.id, name="Vocabulary check", category="general",
                        moodle_item_name="Vocabulary check", moodle_modname="quiz", moodle_cmid=82)
        sess.add_all([quiz, auto])
        store.save_snapshot(sess, course.id, {"moodle_host": "virtual3.uach.mx", "idc": "1234", "sections": [
            {"section": 1, "name": "Make-up Exam", "activities": [
                {"cmid": "81", "name": quiz.name, "modname": "quiz", "grading_method": "mixed"},
            ]},
            {"section": 2, "name": "Practice", "activities": [
                {"cmid": "82", "name": auto.name, "modname": "quiz", "grading_method": "moodle"},
            ]},
        ]}, commit=False)
        sess.commit()
    client = sign_in(TestClient(app, follow_redirects=False), email=professor.email)
    return client, professor, course, quiz, auto


def test_detection_and_pending_scope():
    assert methods.quiz_method(["multichoice", "essay"], "deferredfeedback") == "mixed"
    assert methods.quiz_method(["shortanswer"], "deferredfeedback") == "moodle"
    assert methods.quiz_method(["shortanswer"], "manualgraded") == "assistant"
    assert methods.quiz_method(["essay", "random"], "deferredfeedback") == "review"
    rows = [
        {"full_name": "Jöhn Doe", "email": "a100001@uach.mx", "status": "submitted", "current_grade": "", "current_comment": ""},
        {"full_name": "Other Student", "email": "a100002@uach.mx", "status": "submitted", "current_grade": "0", "current_comment": ""},
        {"full_name": "Draft Only", "email": "a100003@uach.mx", "status": "draft", "current_grade": "", "current_comment": ""},
    ]
    assert activity_submission._pending_targets(rows, "") == [rows[0]]
    assert activity_submission._pending_targets(rows, "John Doe") == [rows[0]]
    assert activity_submission._pending_targets(rows, "100002") == []
    with pytest.raises(activity_grader.InventoryRefused):
        activity_submission._pending_targets(rows, "Unknown Student")
    quiz = [{"id": "10", "heading": "Attempt number 1 for John Doe (100001)"},
            {"id": "11", "heading": "Attempt number 1 for Other Student (100002)"}]
    assert [row["id"] for row in quiz_drafts.select_answers(quiz, "100001")] == ["10"]
    with pytest.raises(activity_grader.InventoryRefused):
        quiz_drafts.select_answers([*quiz, {**quiz[0], "id": "12"}], "John Doe")


def test_assignment_uses_moodle_instructions_for_each_submission_without_a_guide(course_queue, monkeypatch):
    _, professor, course, _, _ = course_queue
    activity = Activity(course_id=course.id, name="Workbook", category="special", max_points=100)
    moodle_instructions = "Answer questions one through four on page ninety."
    submissions = [{"full_name": name, "email": f"a10000{index}@uach.mx", "artifacts": [],
                    "description": moodle_instructions} for index, name in enumerate(("Ada", "Grace"), 1)]
    monkeypatch.setattr(activity_submission, "download_submissions",
                        lambda **kwargs: {"downloads": submissions, "unreadable": [], "maximum_points": 100})
    monkeypatch.setattr(assignment_drafts, "evidence", lambda _: [])
    seen = []

    def review(instructions, guide, evidence, **kwargs):
        seen.append((instructions, guide))
        return assignment_drafts.Review(score_percent=90, feedback="Three answers are complete.",
                                        criteria=["Accuracy", "Completeness"])

    monkeypatch.setattr(assignment_drafts, "review_evidence", review)
    monkeypatch.setattr(activity_submission_writer, "build_submission_plan",
                        lambda item, **kwargs: {"name": item["full_name"], **kwargs})
    result = assignment_drafts.draft(course, activity, object(), owner=professor.email,
                                     is_admin=False, student="", on_step=lambda _: None, for_save=True)
    assert seen == [(moodle_instructions, ""), (moodle_instructions, "")]
    assert result["inferred_criteria"] and len(result["plans"]) == 2


def test_unconfirmed_assignment_can_be_graded_and_setup_returns_to_filters(course_queue, monkeypatch):
    client, professor, course, _, _ = course_queue
    with Session(engine, expire_on_commit=False) as sess:
        activity = Activity(course_id=course.id, name="Workbook activity", category="special",
                            moodle_modname="assign", moodle_cmid=83)
        sess.add(activity)
        snapshot = store.snapshot(sess, course.id)
        snapshot["sections"][1]["activities"].append({
            "cmid": "83", "name": activity.name, "modname": "assign", "grading_method": "review",
        })
        store.save_snapshot(sess, course.id, snapshot, commit=False)
        sess.commit()
    status.save(engine, course, {activity.id: status.binding(course, activity)}, {activity.id: (21, 18)})
    monkeypatch.setattr(routes_grader.jobs, "start",
                        lambda *args, **kwargs: pytest.fail("Opening or configuring an assignment must not grade it"))
    base = f"/courses/{course.id}"
    detail = f"{base}/activities/{activity.id}/grader"
    page = client.get(f"{base}/grader?method=review&category=special")
    link = unescape(re.search(fr'href="({detail}\?[^"]+#grading-method)"', page.text)[1])
    back = parse_qs(urlsplit(link).query)["back"][0]
    assert parse_qs(urlsplit(back).query)["category"] == ["special"]
    assert "Grading method needs review" in page.text and "18 of 21 graded" in page.text
    assert f'value="grade:{activity.id}"' in page.text and "Grade with Course Assistant" in page.text
    source = f"{base}/activities?category=special"
    activities_page = client.get(source)
    activities_link = unescape(re.search(fr'href="({detail}\?[^"]+#grading-method)"', activities_page.text)[1])
    assert urlsplit(parse_qs(urlsplit(activities_link).query)["back"][0]).path == f"{base}/activities"
    setup = client.get(link)
    assert setup.status_code == 200
    assert 'id="grading-method"' in setup.text
    assert setup.text.count(f'action="{detail}/setup"') == 1
    assert detail + "/method" not in setup.text and "Refresh submissions" not in setup.text
    assert "uses default criteria when needed" in setup.text
    assert "https://virtual3.uach.mx/mod/assign/view.php?id=83" in setup.text
    csrf = routes_grader._queue_csrf(professor, course)
    form = {"method": "assistant", "guide": "Check accuracy.", "csrf": csrf, "back": back}
    assert client.post(detail + "/setup", data={**form, "csrf": "invalid"}).status_code == 403
    assert client.post(detail + "/setup", data={**form, "method": "invalid"}).status_code == 422
    with Session(engine) as sess:
        assert sess.get(Activity, activity.id).rubric is None
        assert sess.get(ActivityGradingOverride, activity.id) is None
    # In the chat, "Grade …" is a chat turn now (tests/test_grading_chat.py); the page matches the same way.
    with Session(engine) as sess:
        assert queue.from_prompt("Grade Workbook activity", queue.rows(sess, course.id))["ids"] == [activity.id]

    launched = []
    monkeypatch.setattr(routes_grader.jobs, "start",
                        lambda kind, *, owner, params, work, writes=None: launched.append(params) or 21)
    action = f"grade:{activity.id}"
    data = {"run": action, "csrf": csrf, "selection": str(activity.id)}
    assert client.post(base + "/grader/run", data=data).status_code == 409
    assert not launched
    run = client.post(base + "/grader/run", data={**data, "confirm_grading": action})
    assert run.status_code == 303
    assert launched[0]["live_grading"] is True and launched[0]["activities"] == [activity.id]
    assert launched[0]["mode"] == "live" and launched[0]["origin"] == "grades"

    response = client.post(detail + "/setup", data=form)
    assert response.status_code == 303
    assert response.headers["location"] == back
    with Session(engine) as sess:
        assert sess.get(Activity, activity.id).rubric == "Check accuracy."
        assert sess.get(ActivityGradingOverride, activity.id).method == "assistant"
    page = client.get(f"{base}/grader?category=special")
    assert "Grade with Course Assistant" in page.text
    assert "Grading method needs review" not in page.text

    response = client.post(detail + "/setup", data={
        **form, "method": "detect", "guide": "", "back": "//example.net/redirect",
    })
    assert response.headers["location"] == f"{base}/grader"
    with Session(engine) as sess:
        assert sess.get(Activity, activity.id).rubric is None
        assert sess.get(ActivityGradingOverride, activity.id) is None


def test_quiz_manual_report_accepts_a_page_index(course_queue):
    _, _, course, quiz, _ = course_queue

    class ReportPage:
        def goto(self, url, **kwargs):
            self.url = url

        def locator(self, selector):
            assert selector == f"body.cmid-{quiz.moodle_cmid}.course-{course.moodle_course_id}"
            return self

        def count(self):
            return 1

    browser_page = ReportPage()
    quiz_drafts._report_page(browser_page, "virtual3.uach.mx", course, quiz, page=1, pagesize=20)
    assert parse_qs(urlsplit(browser_page.url).query)["page"] == ["1"]


def test_quiz_manual_report_reads_the_themed_attempt_heading():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('''
                <form id="manualgradingform">
                  <input name="qubaids" value="10">
                  <div class="rui-title-container"><h4>Attempt number 1 for Test Student (100001)</h4></div>
                  <div class="que essay">
                    <div class="qtext">A sample prompt</div>
                    <div class="answer"><textarea class="qtype_essay_response">A sample response</textarea></div>
                    <input name="q10:3_-mark" value="">
                    <input name="q10:3_-maxmark" value="1">
                  </div>
                </form>
            ''')
            result = page.evaluate(quiz_drafts._ANSWERS)
        finally:
            browser.close()
    assert result["ids"] == ["10"]
    assert [answer["id"] for answer in quiz_drafts.select_answers(result["answers"], "100001")] == ["10"]


def test_quiz_form_posts_only_selected_marks_and_preserves_feedback(course_queue):
    from playwright.sync_api import sync_playwright

    _, _, _, quiz, _ = course_queue
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(f'''
                <script>window.M = {{cfg: {{sesskey: "test-key"}}}};</script>
                <form id="manualgradingform" method="post"
                      action="https://virtual3.uach.mx/mod/quiz/report.php?id={quiz.moodle_cmid}&amp;mode=grading&amp;slot=3&amp;qid=88&amp;grade=needsgrading">
                  <input name="qubaids" value="10,11">
                  <input name="slots" value="3">
                  <input name="sesskey" value="test-key">
                  <input name="q10:3_:sequencecheck" value="4">
                  <input name="q10:3_-mark" value="">
                  <textarea name="q10:3_-comment">Existing feedback</textarea>
                  <input name="q11:3_:sequencecheck" value="4">
                  <input name="q11:3_-mark" value="">
                  <textarea name="q11:3_-comment">Another student's feedback</textarea>
                  <input type="submit" value="Save">
                </form>
            ''')
            quiz_writer.prepare_form(page, "virtual3.uach.mx", quiz, "3", "88", [
                {"usage_id": "10", "proposed_grade": 0},
            ])
            data = page.locator("form").evaluate("form => Object.fromEntries(new FormData(form))")
            assert data == {"qubaids": "10", "slots": "3", "sesskey": "test-key",
                            "q10:3_:sequencecheck": "4", "q10:3_-mark": "0",
                            "q10:3_-comment": "Existing feedback"}
            with pytest.raises(activity_grader.InventoryRefused):
                quiz_writer.prepare_form(page, "virtual3.uach.mx", quiz, "3", "88", [
                    {"usage_id": "10", "proposed_grade": 1},
                ])
        finally:
            browser.close()


def test_assignment_form_posts_selected_points_without_student_feedback():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('''
                <form method="post">
                  <input name="sesskey" value="test-key">
                  <input name="quickgrade_10" value="">
                  <input name="grademodified_10" value="0">
                  <input name="gradeattempt_10" value="0">
                  <textarea name="quickgrade_comments_10">Existing feedback</textarea>
                  <input name="quickgrade_11" value="16">
                  <input name="grademodified_11" value="1">
                  <input name="gradeattempt_11" value="0">
                  <input name="outcome_1_10" value="2">
                  <button name="savequickgrades" type="submit">Save</button>
                </form>
            ''')
            save = activity_submission_writer.prepare_submission_form(
                page, moodle_user_id="10", grade="0", feedback=None, expected_current_comment="Existing feedback")
            activity_submission_writer.limit_to_submission_marks(save, ["10"])
            data = page.locator("form").evaluate("form => Object.fromEntries(new FormData(form))")
            assert data == {"sesskey": "test-key", "quickgrade_10": "0", "grademodified_10": "0",
                            "gradeattempt_10": "0"}
            assert page.locator('textarea[name="quickgrade_comments_10"]').input_value() == "Existing feedback"
        finally:
            browser.close()


def test_primary_grading_action_uses_visible_selection(course_queue, monkeypatch):
    client, professor, course, quiz, auto = course_queue
    base = f"/courses/{course.id}/grader"
    monkeypatch.setattr(routes_grader.settings, "dry_run", True)
    monkeypatch.setattr(routes_grader.jobs, "running_for", lambda *args, **kwargs: None)
    dispatched = []
    monkeypatch.setattr(routes_grader, "_run_queue",
                        lambda job, owner, course_id, scope, targets, student, *, apply, approved=None:
                        dispatched.append((owner, course_id, list(targets), apply)))

    def launch(kind, *, owner, params, work, writes=None):
        assert params["activities"] == [quiz.id] and params["live_grading"] is True
        work(21)
        return 21

    monkeypatch.setattr(routes_grader.jobs, "start", launch)
    assert "Grade selected activities (1)" in client.get(base + "?method=mixed").text
    data = {
        "csrf": routes_grader._queue_csrf(professor, course),
        "method": "mixed", "visible_ids": f"{quiz.id},{auto.id}",
    }
    assert client.post(base + "/run", data={**data, "run": "grade_filtered"}).status_code == 409
    assert client.post(base + "/run", data={**data, "run": "grade_selected"}).status_code == 409
    assert client.post(base + "/run", data={**data, "run": "grade_selected", "confirm_grading": f"grade:{quiz.id}"}).status_code == 409
    assert not dispatched
    response = client.post(base + "/run", data={**data, "run": "grade_selected", "confirm_grading": "grade_selected"})
    assert response.status_code == 303
    assert dispatched == [(professor.id, course.id, [quiz.id], True)]


def test_automatic_grading_captures_only_completed_students(course_queue, monkeypatch, tmp_path):
    client, professor, course, quiz, auto = course_queue
    monkeypatch.setattr(automatic.jobs, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(status, "read", lambda *args, **kwargs: {})
    reviewed = [
        {"matricula": "789001", "usage_id": "10", "instructor_note": "Response was very brief."},
        {"matricula": "789002", "usage_id": "11", "instructor_note": "Leave this out."},
        {"matricula": "789002", "usage_id": "11", "slot": "2"},
        {"matricula": "789003", "usage_id": "12"},
    ]

    def draft(*args, for_save, **kwargs):
        assert for_save
        return {"plans": reviewed, "unavailable": []}

    def save(course, activity, identity, plans, *, on_step):
        assert plans == reviewed
        return {"saved": [reviewed[0], reviewed[1], reviewed[3]], "uncertain": 1}

    monkeypatch.setattr(quiz_drafts, "draft", draft)
    monkeypatch.setattr(quiz_writer, "save_marks", save)
    export = tmp_path / "export.csv"
    export.write_text(
        f"Nombre,Apellido(s),Número de ID,Examen:{quiz.name} (Porcentaje),Examen:{auto.name} (Porcentaje)\n"
        "First,Student,789001,85 %,90 %\n"
        "Second,Student,789002,40 %,90 %\n"
        "Third,Student,789003,0 %,90 %\n",
        encoding="utf-8",
    )

    def import_grades(ids, *, student_targets, instructor_notes):
        assert ids == [quiz.id] and student_targets == {quiz.id: {"789001", "789003"}}
        with Session(engine) as sess:
            receipt = ingest_gradebook(sess, course, export, activity_ids=set(ids), student_targets=student_targets,
                                       instructor_notes=instructor_notes)
            sess.commit()
            return receipt

    with Session(engine, expire_on_commit=False) as sess:
        rows = [row for row in queue.rows(sess, course.id) if row["activity"].id == quiz.id]
    result = automatic.run(engine, 21, professor, course, rows, {}, object(), "", import_grades)
    assert result["activities"][str(quiz.id)]["state"] == "moodle_saved"
    assert result["activities"][str(quiz.id)]["captured_grades"] == 2
    with Session(engine) as sess:
        grades = dict(sess.exec(select(Student.matricula, Grade).join(Grade)
                                .where(Grade.activity_id == quiz.id)).all())
        assert set(grades) == {"789001", "789003"}
        assert grades["789001"].value == 85 and "Response was very brief." in grades["789001"].note
        assert grades["789003"].value == 0 and not grades["789003"].note
        assert not sess.exec(select(Student).where(Student.matricula == "789002")).first()
    assert "Response was very brief." in client.get(f"/courses/{course.id}/grades?view=tools").text


def test_filtered_queue_and_prompt_use_the_same_scoped_dispatch(course_queue, monkeypatch):
    client, professor, course, quiz, auto = course_queue
    base = f"/courses/{course.id}"
    with Session(engine) as sess:
        records = queue.rows(sess, course.id)
        bulk = queue.from_prompt("Grade Examen Extraordinario 1 and Vocabulary check for all my students who submited it", records)
        assert bulk == {"ids": [quiz.id, auto.id], "student": "", "error": ""}
        scoped = queue.from_prompt("Grade Examen Extraordinario 1 for all except John Doe", records)
        assert scoped["student"] == "all except John Doe"
    text = client.get(base + "/activities").text
    assert "Graded by" in text and "Notes" in text
    assert 'value="EXTRAORDINARIO" data-special-period selected' in text
    assert "Mixed (detected)" in text
    assert client.get(base + "/grader?method=mixed&period=EXTRAORDINARIO").text.count("data-activity-id=") == 1

    # "Grade …" in the chat is a chat turn now (task 23 step 4, tests/test_grading_chat.py); the
    # page's own prompt matching is unchanged.
    with Session(engine) as sess:
        picked = routes_grader.queue.from_prompt("Grade the Examen Extraordinario 1 only for student John Doe.",
                                                 queue.rows(sess, course.id))
    assert picked == {"ids": [quiz.id], "student": "John Doe", "error": ""}

    fake_calls = []
    monkeypatch.setattr(routes_grader.jobs, "running_for", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_grader.jobs, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_grader.credentials, "resolve_for_professor", lambda *_: object())
    monkeypatch.setattr(assignment_drafts, "draft", lambda *args, **kwargs: pytest.fail("wrong grader"))
    monkeypatch.setattr(quiz_drafts, "draft", lambda course, activity, identity, **kwargs:
                        fake_calls.append(("quiz", activity.id, kwargs["student"])) or {"plans": []})
    monkeypatch.setattr(routes_course, "_gradebook_work", lambda job, owner, course_id, ids:
                        fake_calls.append(("gradebook", course_id, ids)) or {"ok": True, "matched_activity_ids": ids})

    def launch(kind, *, owner, params, work, writes=None):
        assert kind == routes_grader.QUEUE_KIND and owner == professor.email
        assert work(21)["ok"]
        return 21

    monkeypatch.setattr(routes_grader.jobs, "start", launch)
    csrf = routes_grader._queue_csrf(professor, course)
    assert client.post(base + "/grader/run", data={"run": "filtered"}).status_code == 403
    result = client.post(base + "/grader/run", data={"csrf": csrf, "run": "filtered", "method": "mixed",
                                                      "selection": str(quiz.id), "student": "John Doe"})
    assert result.status_code == 303
    assert fake_calls == [("quiz", quiz.id, "John Doe")]
    result = client.post(base + "/grader/run", data={"csrf": csrf, "run": str(auto.id)})
    assert result.status_code == 303
    assert fake_calls[-1] == ("gradebook", course.id, [auto.id])

    assert client.post(base + "/mapping", data={f"grader_{quiz.id}": "instructor"}).status_code == 303
    assert client.get(base + "/grader?method=mixed").text.count("data-activity-id=") == 0
    assert f'data-activity-id="{quiz.id}"' in client.get(base + "/grader?method=instructor").text


def test_saved_views_restore_filters_and_sort_independently(course_queue, sign_in):
    client, professor, course, quiz, auto = course_queue
    base = f"/courses/{course.id}"
    with Session(engine, expire_on_commit=False) as sess:
        another = Activity(course_id=course.id, name="A speaking assignment", category="general")
        sess.add(another)
        sess.commit()

    def save(tab, **form):
        return client.post(f"{base}/activity-view/{tab}", data={
            "csrf": activity_views.csrf(professor.id, course.id, tab), **form,
        })

    assert save("activities", csrf="invalid").status_code == 403
    assert save("activities", category="exam", sort="category").status_code == 303
    assert save("grader", category="general", sort="method").status_code == 303
    returning = sign_in(TestClient(app), email=professor.email)
    activities = returning.get(base + "/activities").text
    grading = returning.get(base + "/grader").text
    assert re.findall(r'data-activity-id="(\d+)"', activities) == [str(quiz.id)]
    assert 'value="category" selected' in activities
    assert re.findall(r'data-activity-id="(\d+)"', grading) == [str(auto.id), str(another.id)]
    assert 'value="method" selected' in grading
    assert save("activities", intent="clear").status_code == 303
    assert returning.get(base + "/activities").text.count("data-activity-id=") == 3
    assert returning.get(base + "/grader").text.count("data-activity-id=") == 2


def test_filtered_reread_updates_only_the_selected_moodle_activity(course_queue, monkeypatch):
    client, professor, course, quiz, auto = course_queue
    before = datetime(2026, 12, 1)
    with Session(engine) as sess:
        schedule = sess.exec(select(CourseSchedule).where(CourseSchedule.course_id == course.id)).one()
        schedule.read_at = before
        sess.add(schedule)
        sess.commit()

    def read(course, professor, *, on_step, grading_targets):
        snapshot = {"idc": "1234", "moodle_host": "virtual3.uach.mx", "sections": [
            {"section": 1, "name": "Make-up Exam", "activities": [
                {"cmid": "81", "name": "Exam renamed", "modname": "quiz", "grading_method": "moodle"},
            ]},
            {"section": 2, "name": "Practice", "activities": [
                {"cmid": "82", "name": "Outside view renamed", "modname": "quiz", "grading_method": "mixed"},
                {"cmid": "83", "name": "New outside view", "modname": "quiz"},
            ]},
        ]}
        assert grading_targets(snapshot) == {"81"}
        return snapshot

    seen = []
    monkeypatch.setattr(activitysync, "read", read)
    monkeypatch.setattr(routes_course.jobs, "running_for", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_course.jobs, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_course, "_work_fragment", lambda *args, **kwargs: "completed")

    def launch(kind, *, owner, params, work, writes=None):
        assert params["activity_ids"] == [quiz.id]
        seen.append(work(21))
        return 21

    monkeypatch.setattr(routes_course.jobs, "start", launch)
    url = f"/courses/{course.id}/activities/import?category=exam"
    assert client.post(url, data={"visible_ids": str(auto.id)}).status_code == 409
    assert client.post(url, data={"visible_ids": f"{quiz.id},{auto.id}"}).status_code == 200
    assert seen[0]["ok"] and seen[0]["matched"] == 1 and seen[0]["created"] == 0
    with Session(engine) as sess:
        snapshot = store.snapshot(sess, course.id)
        assert snapshot["sections"][0]["activities"][0]["grading_method"] == "moodle"
        assert snapshot["sections"][1]["activities"][0]["grading_method"] == "moodle"
        assert len(snapshot["sections"][1]["activities"]) == 1
        assert sess.exec(select(CourseSchedule).where(CourseSchedule.course_id == course.id)).one().read_at == before
        assert {row.name for row in sess.exec(select(Activity).where(Activity.course_id == course.id))} == {
            "Exam renamed", auto.name,
        }


def test_clearing_suggested_makeup_period_stays_unassigned(course_queue):
    client, _, course, quiz, auto = course_queue
    base = f"/courses/{course.id}"
    period_select = f'name="partial_{quiz.id}"'
    period_options = rf'{period_select}[^>]*>(.*?)</select>'
    view = client.get(base + "/activities?period=EXTRAORDINARIO").text
    options = re.search(period_options, view, re.S).group(1)
    assert 'value="EXTRAORDINARIO" data-special-period selected' in options
    assert 'value="unassigned"' in options

    saved = client.post(base + "/mapping?period=EXTRAORDINARIO", data={f"partial_{quiz.id}": "unassigned"})
    assert saved.status_code == 303
    assert period_select not in client.get(saved.headers["location"]).text
    page = client.get(base + "/activities").text
    options = re.search(period_options, page, re.S).group(1)
    assert re.search(r'value="unassigned"\s+selected', options)
    assert 'value="EXTRAORDINARIO" data-special-period selected' not in options
    assert f'data-activity-id="{quiz.id}"' not in client.get(base + "/grader?period=EXTRAORDINARIO").text

    with Session(engine) as sess:
        ordinary = Partial(course_id=course.id, name="Partial 1", sega_evaluacion="PARCIAL 1")
        sess.add(ordinary)
        sess.commit()
        assert quiz.id not in {p.activity_id for p in activitymap.propose(sess, course)}
        assert auto.id in {p.activity_id for p in activitymap.propose(sess, course)}
        assert sess.get(Activity, quiz.id).partial_id is None
        assert sess.get(ActivityUnassigned, quiz.id) is not None

    assert client.post(base + "/mapping", data={f"partial_{quiz.id}": "EXTRAORDINARIO"}).status_code == 303
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id is not None
        assert sess.get(ActivityUnassigned, quiz.id) is None
    assert client.post(base + "/mapping", data={f"partial_{quiz.id}": ""}).status_code == 303
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id is None
        assert sess.get(ActivityUnassigned, quiz.id) is not None


@pytest.mark.parametrize("tab", ["activities", "grader"])
def test_unassigned_period_is_a_saved_filter(course_queue, tab):
    client, professor, course, quiz, auto = course_queue
    base = f"/courses/{course.id}"
    saved = client.post(f"{base}/activity-view/{tab}", data={
        "csrf": activity_views.csrf(professor.id, course.id, tab), "period": "unassigned",
    })
    assert saved.status_code == 303
    page = client.get(saved.headers["location"]).text
    assert re.search(r'<option value="unassigned" selected>\s*Unassigned\s*</option>', page)
    assert re.findall(r'data-activity-id="(\d+)"', page) == [str(auto.id)]

    assert client.post(base + "/mapping", data={f"partial_{quiz.id}": "unassigned"}).status_code == 303
    page = client.get(saved.headers["location"]).text
    assert re.findall(r'data-activity-id="(\d+)"', page) == [str(quiz.id), str(auto.id)]


def test_moodle_status_check_respects_the_view_and_supplies_saved_filter(course_queue, monkeypatch):
    client, professor, course, quiz, auto = course_queue
    base = f"/courses/{course.id}"
    monkeypatch.setattr(routes_grader.credentials, "resolve_for_professor", lambda _: object())

    def read(course, activities, identity, *, on_step):
        assert [activity.id for activity in activities] == [quiz.id]
        return {quiz.id: (2, 1)}

    launched = {}

    def launch(kind, *, owner, params, work, writes=None):
        assert kind == routes_grader.STATUS_KIND and params["activities"] == [quiz.id]
        assert params["mode"] == "status" and params["origin"] == "grades"
        job_id = routes_grader.jobs.create(kind, owner=owner, params=params)
        launched[job_id] = work
        return job_id

    monkeypatch.setattr(status, "read", read)
    monkeypatch.setattr(routes_grader.jobs, "start", launch)
    data = {"csrf": routes_grader._queue_csrf(professor, course), "run": "check_status",
            "category": "exam", "visible_ids": f"{quiz.id},{auto.id}"}
    headers = {"HX-Request": "true"}
    response = client.post(base + "/grader/run", data=data, headers=headers)
    assert response.status_code == 200
    assert "Starting the status check…" in response.text and "spin" in response.text
    assert "<html" not in response.text
    job_id = next(iter(launched))
    poll = f"{base}/grader/runs/{job_id}"
    assert f'hx-get="{poll}"' in response.text
    assert f'hx-get="{poll}"' in client.post(base + "/grader/run", data=data, headers=headers).text
    assert len(launched) == 1
    routes_grader.jobs.update(job_id, status="running", result={"stage": "checking", "activity": 1, "total": 1})
    assert "Checking activity 1 of 1 in Moodle…" in client.get(poll, headers=headers).text
    routes_grader.jobs.update(job_id, status="done", result=launched[job_id](job_id))
    updated = client.get(poll, headers=headers)
    assert "hx-refresh" not in updated.headers
    assert "hx-get" not in updated.text
    assert "Updated 1 of 1 activity statuses." in updated.text
    assert "1 of 2 graded" in updated.text
    assert f'id="grading-status-{quiz.id}"' in updated.text
    assert 'hx-swap-oob="outerHTML"' in updated.text
    assert f'id="grading-status-{auto.id}"' not in updated.text
    assert client.post(base + "/activity-view/grader", data={
        "csrf": activity_views.csrf(professor.id, course.id, "grader"), "status": "needs_grading",
    }).status_code == 303
    page = client.get(base + "/grader").text
    assert 'value="needs_grading" selected' in page
    assert "1 of 2 graded" in page
    assert re.findall(r'data-activity-id="(\d+)"', page) == [str(quiz.id)]


def test_status_counts_distinguish_finished_graded_and_open_attempts():
    report = {"total": "Attempts: 3", "paginated": False, "rows": [
        {"id": "1", "status": "Finished", "grade": "0.00"},
        {"id": "2", "status": "Finished", "grade": "Requires grading"},
        {"id": "3", "status": "In progress", "grade": "—"},
    ]}
    assert status.quiz_counts(report) == (2, 1)
    assert status.quiz_counts({"total": "Attempts: 0", "paginated": False, "rows": []}) == (0, 0)
    with pytest.raises(activity_grader.InventoryRefused):
        status.quiz_counts({**report, "total": "Attempts: 4"})
    assert status.assignment_counts({"Submitted": "5", "Needs grading": "2"}) == (5, 3)


def test_gradebook_sega_preview_limits_special_grades_to_the_registered_roster(course_queue):
    client, professor, course, quiz, auto = course_queue
    base = f"/courses/{course.id}"
    with Session(engine, expire_on_commit=False) as sess:
        ordinary = Partial(course_id=course.id, name="Period A", sega_evaluacion="PARCIAL 1",
                           weight_general=1, weight_special=0, weight_exam=0)
        special = Partial(course_id=course.id, name="Make-up period", sega_evaluacion="EXTRAORDINARIO",
                          weight_general=0, weight_special=0, weight_exam=1)
        registered = Student(matricula=f"77{course.id:06}", full_name="Registered Student")
        other = Student(matricula=f"78{course.id:06}", full_name="Unregistered Student")
        missing = {"matricula": f"79{course.id:06}", "name": "Awaiting Moodle grade"}
        sess.add_all([ordinary, special, registered, other])
        sess.flush()
        sess.get(Activity, quiz.id).partial_id = special.id
        sess.get(Activity, auto.id).partial_id = ordinary.id
        sess.add_all([Enrollment(course_id=course.id, student_id=registered.id),
                      PartialGrade(partial_id=ordinary.id, student_id=registered.id, value_0_10=8.4),
                      Grade(activity_id=auto.id, student_id=registered.id, value=84, source="moodle_csv"),
                      Grade(activity_id=quiz.id, student_id=registered.id, value=95.05, source="moodle_csv"),
                      Grade(activity_id=quiz.id, student_id=other.id, value=100, source="moodle_csv")])
        exams = special_exams.merge([], [{"key": "1:2", "group_id": "1", "period": "EXTRAORDINARIO",
                    "date": "2097-05-05", "group": sega_group_code(course.group_code), "subject": course.subject,
                    "students": [{"matricula": registered.matricula, "name": registered.full_name}, missing]}],
                    at=datetime(2097, 5, 1))
        sess.add(SegaExamSnapshot(professor_id=professor.id, semester_id=course.semester_id, job_id=1,
                                 checked_at=datetime(2097, 5, 1), exams_json=json.dumps(exams)))
        sess.commit()

    gradebook = client.get(base + "/grades?view=tools").text
    assert f'name="period_id" value="{special.id}"' in gradebook
    assert "Examen Extraordinario 1 · 100%" in gradebook
    url = base + "/grades/sega-preview"
    single = client.get(url, params={"period_id": special.id}).text
    assert "95.05" in single and "Awaiting Moodle grade" in single
    assert "Unregistered Student" not in single and "8.4" not in single
    multi = client.get(url, params=[("period_id", ordinary.id), ("period_id", special.id)]).text
    all_periods = client.get(url, params={"selection": "all"}).text
    assert all("95.05" in page and "8.4" in page for page in (multi, all_periods))
    assert client.get(url, params={"period_id": 9876543}).status_code == 404


@pytest.mark.parametrize("lang, words", [("en", ["Video: 1:15", "Watch it on YouTube", "Voice recording: 0:12", "isn&#39;t public"]),
                                         ("es", ["Video: 1:15", "Verlo en YouTube", "Grabación de voz: 0:12", "no es público"])])
def test_a_draft_shows_the_video_or_the_recording_it_is_about(course_queue, monkeypatch, lang, words):
    client, _, course, quiz, _ = course_queue
    draft = {"proposed_grade": 7, "maximum_points": 10, "proposed_feedback": "You showed the bridge.", "criteria": [], "mistakes": []}
    result = {"state": "drafted", "plans": [
        {**draft, "full_name": "Ada Example", "heard": "Hello, this is a bridge", "seconds": 75, "videos": ["https://www.youtube.com/watch?v=abcdefghijk"]},
        {**draft, "full_name": "Grace Example", "heard": "Good morning", "seconds": 12}],
        "unavailable": [{"name": "Alan Example", "reason": videos.NOT_PUBLIC}]}
    monkeypatch.setattr(routes_grader, "_queue_job", lambda *_: {
        "id": 1, "kind": routes_grader.QUEUE_KIND, "status": "done", "running": False, "stale": False,
        "params": {"mode": "preview", "dry_run": True}, "result": {"activities": {str(quiz.id): result}}})
    client.cookies.set("musai_lang", lang)
    page = client.get(f"/courses/{course.id}/grader/runs/1").text
    assert all(word in page for word in words), page
    assert page.count('href="https://www.youtube.com/watch?v=abcdefghijk"') == 1
