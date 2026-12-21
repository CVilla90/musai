import json
from datetime import date

import pandas as pd
import pytest
from sqlmodel import select, Session, SQLModel, create_engine

from musai.coursedates.recovery import plan
from musai.grading.recovery import prepare, preview, score
from musai.models import Activity, Course, Enrollment, Grade, Partial, PartialGrade, Semester, Student

DUE = "2026-09-13T23:59:00-06:00"
CLOSE = "2026-10-18T23:59:00-06:00"


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as sess:
        yield sess
    engine.dispose()


@pytest.mark.parametrize("raw,expected", [(100, 80), (90, 72), (70, 56), (0, 0)])
def test_late_raw_score_is_scaled_not_capped(raw, expected):
    assert score(raw_pct=raw, submitted_at="2026-09-14T00:00:00-06:00",
                 original_due=DUE, closes_at=CLOSE, baseline_pct=0)["effective_pct"] == expected


def test_deadline_inclusive_offset_aware_and_existing_work_protected():
    args = dict(raw_pct=100, original_due=DUE, closes_at=CLOSE, baseline_pct=0)
    assert score(**args, submitted_at="2026-09-14T05:59:00+00:00")["effective_pct"] == 100
    assert score(**args, submitted_at=CLOSE)["effective_pct"] == 80
    assert score(**args, submitted_at="2026-10-19T00:00:00-06:00")["effective_pct"] == 0
    assert score(**args, submitted_at=CLOSE, on_time_protected=True)["effective_pct"] == 0
    args["baseline_pct"] = 90
    assert score(**args, submitted_at=CLOSE)["effective_pct"] == 90


@pytest.mark.parametrize("raw", [float("nan"), float("inf"), -1, 101])
def test_invalid_score_refuses(raw):
    with pytest.raises(ValueError):
        score(raw_pct=raw, submitted_at=CLOSE, original_due=DUE, closes_at=CLOSE, baseline_pct=0)


def test_naive_submission_time_refuses():
    with pytest.raises(ValueError, match="offset"):
        score(raw_pct=100, submitted_at="2026-09-15T12:00:00", original_due=DUE,
              closes_at=CLOSE, baseline_pct=0)


def inspection():
    return {"moodle_course_id": "123", "activities": [
        {"activity_id": 1, "cmid": "10", "modname": "quiz", "name": "Quiz", "section": 1,
         "tab": "First Term", "original_due": DUE, "recovery_close": CLOSE,
         "controls": {"visible": "1", "availabilityconditionsjson": ""}},
        {"activity_id": 2, "cmid": "20", "modname": "assign", "name": "Workbook", "section": 2,
         "tab": "Workbook", "original_due": DUE, "recovery_close": CLOSE,
         "controls": {"visible": "1", "availabilityconditionsjson": ""}}]}


def test_reopening_changes_only_access_close_not_due_or_maximum_or_attempts():
    result = plan(inspection())
    assert [(a.cmid, c.field) for a in result.writable for c in a.changes] == [
        ("10", "timeclose"), ("20", "cutoffdate")]
    assert all(not a.dependents for a in result.writable)


def test_availability_restriction_refuses_false_open():
    data = inspection()
    data["activities"][0]["controls"]["availabilityconditionsjson"] = '{"c":[{"type":"date"}]}'
    with pytest.raises(ValueError, match="restrictions"):
        plan(data)


def test_empty_availability_serializations_are_equal_but_real_changes_are_not():
    from musai.coursedates.recovery import same_controls
    assert same_controls({"visible": "1", "availabilityconditionsjson": ""},
                         {"visible": "1", "availabilityconditionsjson": '{"op":"&","c":[],"showc":[]}'})
    assert not same_controls({"visible": "1"}, {"visible": "0"})
    assert not same_controls({}, {"availabilityconditionsjson": '{"c":[{"type":"date"}]}'})


@pytest.fixture
def saved_window(session):
    s = session
    sem = Semester(name="test", starts_on=date(2026, 8, 10), ends_on=date(2026, 12, 1))
    s.add(sem); s.flush()
    course = Course(semester_id=sem.id, subject="English", group_code="test", level=1, moodle_course_id="123")
    s.add(course); s.flush()
    partial = Partial(course_id=course.id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
    student = Student(matricula="123", full_name="Example Student")
    s.add(partial); s.add(student); s.flush()
    s.add(Enrollment(course_id=course.id, student_id=student.id))
    acts = []
    for index, category in enumerate(("general", "special", "exam"), 1):
        a = Activity(course_id=course.id, partial_id=partial.id, name=category, moodle_item_name=category,
                     category=category, moodle_cmid=index, moodle_modname="quiz")
        s.add(a); s.flush(); acts.append(a)
        s.add(Grade(activity_id=a.id, student_id=student.id, value=0 if category == "special" else 100))
    s.add(PartialGrade(partial_id=partial.id, student_id=student.id, value_0_10=8, sega_status="saved"))
    s.commit()
    window = prepare(s, course, partial, actor="test")
    window.inspection_json = json.dumps({"activities": [
        {"activity_id": a.id, "original_due": DUE, "recovery_close": CLOSE} for a in acts]})
    s.add(window); s.commit()
    return course, partial, student, acts, window


def test_preparation_is_immutable_and_preview_is_separate(session, saved_window):
    course, partial, student, acts, window = saved_window
    before = window.baseline_json
    evidence = [{"student_id": student.id, "activity_id": acts[1].id,
                 "raw_pct": 100, "submitted_at": CLOSE, "original_submission": "missing",
                 "score_basis": "raw_rubric", "evidence_ref": "sha256:example"}]
    result = preview(window, evidence)
    assert result["totals"][0]["recorded"] == 8
    assert result["totals"][0]["proposed_exact"] == 9.6
    assert preview(window, evidence)["totals"] == result["totals"]
    assert session.exec(select(PartialGrade)).one().value_0_10 == 8
    assert session.exec(select(Grade).where(Grade.activity_id == acts[1].id)).one().value == 0
    assert prepare(session, course, partial, actor="test").baseline_json == before
    with pytest.raises(ValueError, match="Duplicate"):
        preview(window, evidence * 2)
    evidence[0]["original_submission"] = "unknown"
    with pytest.raises(ValueError, match="needs review"):
        preview(window, evidence)


def test_regular_import_cannot_bypass_recovery_penalty(session, saved_window, monkeypatch):
    from musai.grading import ingest
    course, _, _, acts, _ = saved_window
    monkeypatch.setattr(ingest, "load_roster", lambda _: pd.DataFrame([
        {"matricula": "123", "full_name": "Example Student"}]))
    monkeypatch.setattr(ingest, "load_gradebook", lambda _: pd.DataFrame([
        {"matricula": "123", "activity": "special", "pct": 100}]))
    result = ingest.ingest_gradebook(session, course, "unused")
    assert result["recovery_grades_preserved"] == 1
    assert session.exec(select(Grade).where(Grade.activity_id == acts[1].id)).one().value == 0


def test_recovery_page_distinguishes_no_grading_from_no_submissions(session, saved_window, monkeypatch):
    from starlette.requests import Request
    from musai.web import routes_recovery
    course, _, _, _, _ = saved_window
    monkeypatch.setattr(routes_recovery, "engine", session.bind)
    monkeypatch.setattr(routes_recovery, "owned_course", lambda *args: (None, course))
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [],
                       "query_string": b"", "session": {}})
    response = routes_recovery.recovery_view(request, course.id)
    body = response.body.decode()
    assert response.status_code == 200
    assert "Example Student" in body
    assert "8.0" in body
    assert "No recovery grading has been requested" in body
    assert "this is not a live submission count" in body


def test_the_chat_reads_a_recovery_windows_status(session, saved_window, monkeypatch):
    from musai.assistant import course_history, course_reader
    course, _, _, _, window = saved_window
    monkeypatch.setattr("musai.db.ro_engine", session.bind)
    tool = {t.__name__: t for t in course_reader.course_tools(course.id, lambda: ({}, 0))}["recovery_windows"]
    told = tool()
    assert [(w["partial"], w["status"], w["late_multiplier"], w["preserved_students"]) for w in told["windows"]] == [
        ("Parcial 1", "prepared", 0.8, 1)]
    assert "late work" in told["note"]
    window.status, window.inspection_json = "open", json.dumps({"closes_at": "2026-01-01T00:00:00-06:00"})
    session.add(window); session.commit()
    assert tool()["windows"][0]["status"] == "awaiting_manual_grading"
    assert "Prepared a recovery window for Parcial 1, keeping its original grades" in [
        what for _when, what in course_history.changes(session, course, 7)]


def test_empty_workbook_recovery_spends_no_ai(session, saved_window, monkeypatch, tmp_path):
    from musai.grading import workbook_workflow
    from musai.grading.recovery import draft_workbook
    course, partial, _, acts, window = saved_window
    monkeypatch.setattr(workbook_workflow, "draft_batch", lambda **kwargs: pytest.fail("No AI expected"))
    (tmp_path / "draft.json").write_text('{"stale_proposal": true}')
    result = draft_workbook(window=window, batch={"downloads": []}, course=course,
                            partial=partial, activity=acts[1], profile=None,
                            output=tmp_path / "draft.json", submission_evidence={})
    assert result["ai_calls"] == 0
    assert json.loads((tmp_path / "draft.json").read_text()) == result


def test_workbook_reuses_raw_drafts_and_keeps_penalty_out_of_ai(session, saved_window, monkeypatch, tmp_path):
    from musai.grading import workbook_workflow
    from musai.grading.recovery import draft_workbook
    course, partial, student, acts, window = saved_window
    calls = []
    def draft(**kwargs):
        calls.append(kwargs)
        return {"usage": {"ai_calls": 0, "cache_hits": 1}, "rows": [
            {"decision": "approved", "plan": {"moodle_user_id": "7"},
             "vision": {"proposed_grade": 90}}]}
    monkeypatch.setattr(workbook_workflow, "draft_batch", draft)
    output = tmp_path / "recovery.json"
    result = draft_workbook(window=window, batch={"downloads": [{"moodle_user_id": "7"}]},
                            course=course, partial=partial, activity=acts[1], profile=None,
                            output=output, submission_evidence={"7": {
                                "student_id": student.id, "submitted_at": CLOSE,
                                "original_submission": "missing", "evidence_ref": "artifact:hash"}})
    assert calls[0]["allow_existing"] is True
    assert result["evidence"][0]["raw_pct"] == 90
    assert result["proposal"]["decisions"][0]["effective_pct"] == 72
    assert json.loads(output.read_text())["mode"] == "recovery_proposal"


def test_normal_calendar_cannot_close_recovery(session, saved_window):
    from musai.coursedates import store
    course, _, _, acts, _ = saved_window
    store.save_settings(session, course.id, starts="2026-08-10", ends="2026-11-22")
    store.save_snapshot(session, course.id, {"sections": [
        {"section": 1, "name": "First Term", "activities": [
            {"cmid": str(acts[0].moodle_cmid), "modname": "quiz", "name": "General"}]},
        {"section": 2, "name": "Exam 1", "activities": []},
        {"section": 3, "name": "Exam 2", "activities": []}]})
    _, _, _, date_plan = store.compose(session, course)
    assert not date_plan.writable
    assert date_plan.activities[0].status == "skipped"
