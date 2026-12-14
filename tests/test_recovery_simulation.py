from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select

from musai import jobs
from musai.config import settings
from musai.grading import recovery_simulation as pilot
from musai.grading.recovery import score
from musai.models import Course, Enrollment, Grade, PartialGrade, Professor, RecoveryWindow, Semester, Student


def test_complete_simulation_tracks_grading_recovery_and_roster_changes():
    result = pilot.run()
    assert result["simulation"] and result["gemini_tokens"] == 0
    assert result["example_score"] == {"raw_pct": 90, "effective_pct": 63}
    assert [event["pending"] for event in result["events"] if event["event"] == "grading_pending"] == [2, 1]
    assert sum(e["event"] == "recovery_opened" for e in result["events"]) == 1
    assert result["regrades"]["single"] == {"evaluated": 1, "reused": 0, "protected": 0, "flags": 1}
    assert result["regrades"]["changed"]["evaluated"] == 1
    assert result["regrades"]["repeat"]["evaluated"] == 0
    assert result["regrades"]["repeat"]["reused"] == 2
    assert result["deadlines"][pilot.HOMEWORK]["duedate"] == result["original_due"]
    assert result["deadlines"][pilot.QUIZ]["timeclose"] == result["course_end"]
    assert result["deadlines"][pilot.HOMEWORK]["cutoffdate"] == result["course_end"]
    rows = {row["id"]: row for row in result["roster"]}
    assert rows["01"]["original"] == rows["01"]["recovery"] == 8.8
    assert rows["02"]["original"] == 4.0 and rows["02"]["recovery"] == 7.3
    assert rows["03"]["disposition"] == "dropped" and rows["03"]["original_items"] == 1
    assert rows["05"]["disposition"] == "late" and rows["05"]["recovery"] is None


def test_automatic_reopening_waits_for_deadline_and_checks_roster():
    state = pilot.Simulation()
    state.join("01", "Learner 01")
    state.finalize_original("01", pilot.QUIZ, 80)
    state.finalize_original("01", pilot.HOMEWORK, None)
    assert state.opened_at is None
    state.now = pilot.ORIGINAL_DUE
    assert not state.check_reopening()
    state.now += timedelta(minutes=1)
    assert state.check_reopening()
    assert not state.check_reopening() and state.date_writes == 2
    state.now = pilot.COURSE_END + timedelta(minutes=1)
    with pytest.raises(ValueError, match="outside"):
        state.submit("01", pilot.HOMEWORK, "late", "Too late", 90)


def test_completion_requires_at_least_one_eligible_learner():
    state = pilot.Simulation()
    state.join("01", "Learner 01")
    state.now = pilot.ORIGINAL_DUE + timedelta(minutes=1)
    state.drop("01")
    state.join("02", "Late Learner")
    assert state.enrolled_for_partial() == []
    assert state.opened_at is None


def test_changed_work_compares_content_and_rubric_and_reuses_same_content_on_a_new_attempt():
    state = pilot.Simulation()
    state.join("01", "Learner 01")
    state.now = pilot.ORIGINAL_DUE + timedelta(minutes=1)
    state.finalize_original("01", pilot.QUIZ, 80)
    state.finalize_original("01", pilot.HOMEWORK, None)
    state.submit("01", pilot.HOMEWORK, "first", "Hello, I am a student.", 90)
    assert state.regrade()["evaluated"] == 1

    state.submit("01", pilot.HOMEWORK, "second", "Hello, I am a student.", 99)
    assert state.regrade()["reused"] == 1
    cached = state.raw_grades[("01", pilot.HOMEWORK)]
    assert cached["raw_pct"] == 90 and cached["attempt_id"] == "second"

    state.submit("01", pilot.HOMEWORK, "second", "Hello, I am an English student.", 95)
    assert state.regrade()["evaluated"] == 1
    state.rubric = "introduction-v2"
    assert state.regrade()["evaluated"] == 1


def test_configured_rate_applies_only_within_actual_recovery_window():
    options = {"raw_pct": 90, "original_due": "2027-02-21T23:59-06:00", "baseline_pct": None,
               "closes_at": "2027-05-28T23:59-06:00", "opens_at": "2027-02-22T08:00-06:00", "multiplier": Decimal("0.70")}
    assert score(**options, submitted_at="2027-02-22T07:59-06:00")["status"] == "outside_window"
    assert score(**options, submitted_at="2027-02-22T08:00-06:00")["effective_pct"] == 63
    assert score(**options, submitted_at=options["original_due"])["effective_pct"] == 90


def test_course_simulation_is_owner_only_and_leaves_grade_tables_empty(sign_in, monkeypatch, tmp_path):
    from musai.web.app import app
    from musai.web import routes_course, routes_recovery

    engine = create_engine(f"sqlite:///{(tmp_path / 'simulation.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    for module in (jobs, routes_course, routes_recovery):
        monkeypatch.setattr(module, "engine", engine)
    monkeypatch.setattr(settings, "moodle_development_space_enabled", True)
    monkeypatch.setattr(settings, "app_base_url", "")
    with Session(engine, expire_on_commit=False) as session:
        professor = Professor(email=settings.owner_email)
        semester = Semester(name="Simulation", starts_on=date(2027, 1, 18), ends_on=date(2027, 5, 28))
        session.add_all([professor, semester])
        session.flush()
        course = Course(group_code=pilot.PILOT_GROUP, subject="English I", level=1, moodle_env="staging",
                        moodle_course_id=pilot.PILOT_MOODLE_ID, professor_id=professor.id, semester_id=semester.id)
        other = Course(group_code="Other stage course", subject="English I", level=1, moodle_env="staging",
                       moodle_course_id="163", professor_id=professor.id, semester_id=semester.id)
        session.add_all([course, other])
        session.commit()

    url = f"/courses/{course.id}/recovery/simulation"
    with TestClient(app) as client:
        sign_in(client, email=professor.email)
        assert url in client.get(f"/courses/{course.id}/workspace/grading").text
        assert client.get(url).status_code == 200
        assert client.post(url, data={"csrf": "bad"}).status_code == 403
        response = client.post(url, data={"csrf": routes_recovery._simulation_token(professor.id, course.id)},
                               follow_redirects=False)
        assert response.status_code == 303
        result_url = response.headers["location"]
        result = client.get(result_url)
        assert result.status_code == 200 and "Learner 02" in result.text and "63/100" in result.text
        assert client.get(f"/courses/{other.id}/recovery/simulation").status_code == 404
        client.cookies.clear()
        sign_in(client, email="another@uach.mx")
        assert client.get(result_url).status_code == 404

    with Session(engine) as session:
        for table in (Student, Enrollment, Grade, PartialGrade, RecoveryWindow):
            assert session.exec(select(table)).first() is None
    job_id = int(result_url.rsplit("=", 1)[1])
    job = jobs.get(job_id, owner=professor.email)
    assert job["status"] == "done" and job["params"]["simulation"]
    assert any(event["event"] == "recovery_opened" for event in job["result"]["events"])
    assert all(event["job_id"] == job_id for event in job["result"]["events"])
