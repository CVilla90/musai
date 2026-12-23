"""Schedules, roster freshness, and the faculty boundary for Special Exams."""

from datetime import date, datetime
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai import special_exams
from musai.automation.sega_exams import ExamReadError, _registrations, _schedule
from musai.db import engine
from musai.models import Activity, Course, JobRequest, Partial, PartialGrade, Semester
from musai.professors import get_or_create
from musai.sega_periods import EXTRAORDINARIO, SUFICIENCIA
from musai.semesters import ensure_current_semester
from musai.web.app import app
from musai.web import routes_special_exams as routes


def schedule_row(group, group_id, evaluation_id, period, *, day="09/12/2026",
                 subject="INGLES II", faculty="FEFYCD"):
    return {
        "cells": [faculty, "TEST-201", subject, group, "T", period, day,
                  "12:00:00 Hrs. - 14:00:00 Hrs.", "VIRTUAL", "Alumnos"],
        "key": f"openModal({group_id},{evaluation_id})",
    }


def exam_schedule(*rows):
    return _schedule(list(rows), start=date(2026, 7, 1), end=date(2026, 12, 31))


def test_schedule_uses_sega_periods_and_current_term():
    exams = exam_schedule(
        schedule_row("2ED-B", 10, 1, EXTRAORDINARIO),
        schedule_row("2ED-B", 10, 2, "TÍTULO DE SUFICIENCIA"),
        schedule_row("2ED-B", 10, 3, "EXAMEN FINAL ORDINARIO"),
        schedule_row("2ED-A", 20, 4, SUFICIENCIA, day="09/06/2026"),
    )
    assert [exam["period"] for exam in exams] == [EXTRAORDINARIO, SUFICIENCIA]
    assert (exams[0]["key"], exams[0]["date"], exams[0]["starts"], exams[0]["ends"]) == (
        "10:1", "2026-12-09", "12:00", "14:00")
    with pytest.raises(ExamReadError):
        exam_schedule({**schedule_row("2ED-B", 10, 1, EXTRAORDINARIO), "key": ""})
    with pytest.raises(ExamReadError):
        _registrations({"error": "not authenticated"})


def test_roster_diff_keeps_last_verified_list_when_sega_is_unavailable():
    exam, = exam_schedule(schedule_row("2ED-B", 10, 1, EXTRAORDINARIO))
    ada = {"Matricula": "100001", "Alumno": "Ada Student"}
    sam = {"Matricula": 100002, "Alumno": "Sam Student"}
    first, later = datetime(2026, 12, 9, 14), datetime(2026, 12, 9, 15)
    initial = special_exams.merge([], [{**exam, "students": _registrations([ada])}], at=first)
    assert not initial[0]["students"][0]["new"]
    unavailable = special_exams.merge(initial, [{**exam, "students": None}], at=later)
    assert not unavailable[0]["current"]
    assert unavailable[0]["students"] == initial[0]["students"]
    assert unavailable[0]["roster_checked_at"] == first.isoformat()
    recovered = special_exams.merge(unavailable, [{**exam, "students": _registrations([sam])}], at=later)
    assert recovered[0]["students"] == [{"matricula": "100002", "name": "Sam Student", "new": True}]
    assert recovered[0]["removed"] == 1
    empty = special_exams.merge(recovered, [{**exam, "students": _registrations([])}], at=later)
    assert empty[0]["current"] and empty[0]["students"] == []


@pytest.fixture
def exam_courses():
    uid = uuid4().hex[:8]  # professors of their own: these courses and jobs stay in the shared test database
    with Session(engine, expire_on_commit=False) as sess:
        owner = get_or_create(sess, email=f"exam.owner.{uid}@uach.mx", full_name="Exam Professor")
        other = get_or_create(sess, email=f"exam.other.{uid}@uach.mx", full_name="Other Professor")
        term = ensure_current_semester(sess)
        courses = [
            Course(professor_id=professor.id, semester_id=term.id, group_code=group,
                   subject="Inglés II", level=2, moodle_course_id=moodle_id, moodle_server=server)
            for professor, group, moodle_id, server in [
                (owner, "2-LED-B", "101", "virtual3"), (owner, "2-LED-A", "102", "aulas1"),
                (other, "2-LED-B", "103", "aulas2"),
            ]
        ]
        sess.add_all(courses)
        sess.commit()
        return owner, other, term, courses


def test_global_board_filters_and_refresh_claims_preserve_account_scope(sign_in, monkeypatch, exam_courses):
    owner, other, term, (here, there, theirs) = exam_courses
    client = TestClient(app, follow_redirects=False)
    sign_in(client, email=owner.email)
    monkeypatch.setattr(routes, "get_credential", lambda *_: True)
    launched = []
    monkeypatch.setattr(routes.jobs, "launch", lambda job_id, kind, **kwargs: launched.append(job_id))
    path = "/special-exams"
    legacy = f"/courses/{here.id}/special-exams"
    assert client.get(path).status_code == 200
    old_link = client.get(legacy)
    assert old_link.status_code == 303
    assert parse_qs(urlsplit(old_link.headers["location"]).query) == {
        "semester_id": [str(term.id)], "group": ["2ED-B"], "subject": ["Inglés II"],
    }
    assert client.get(f"/courses/{theirs.id}/special-exams").status_code == 404
    assert client.post("/special-exams/refresh").status_code == 403
    data = {"csrf": routes._csrf(owner.id)}
    first = client.post("/special-exams/refresh?group=2ED-B&sort=students", data=data)
    assert first.status_code == 303
    assert parse_qs(urlsplit(first.headers["location"]).query) == {
        "semester_id": [str(term.id)], "group": ["2ED-B"], "sort": ["students"],
        "refresh_job_id": [str(launched[0])],
    }
    assert client.post("/special-exams/refresh?group=2ED-A", data=data).status_code == 303
    assert len(launched) == 1
    assert "Checking the schedule" in client.get(path).text
    assert client.get(path, headers={"HX-Request": "true"}).status_code == 204

    exams = exam_schedule(
        schedule_row("2ED-B", 10, 1, EXTRAORDINARIO),
        schedule_row("2ED-A", 20, 2, SUFICIENCIA),
        schedule_row("3MH-A", 30, 2, SUFICIENCIA, subject="INGLES III"),
        schedule_row("2ED-D", 40, 2, SUFICIENCIA, subject="OTHER SUBJECT", faculty="OTHER"),
    )
    registrations = {
        "10:1": [{"name": "Synthetic Student", "matricula": "100001"}],
        "20:2": [{"name": "Test Student A", "matricula": "100002"}, {"name": "Test Student B", "matricula": "100003"}],
        "30:2": None,
        "40:2": [],
    }
    for exam in exams:
        exam["students"] = registrations[exam["key"]]
    with Session(engine) as sess:
        matches = special_exams.match_courses(sess, owner.id, term.id, exams)
        assert {key: course.id for key, course in matches.items()} == {"10:1": here.id, "20:2": there.id}
    routes._save_snapshot(launched[0], owner.id, term.id, exams, datetime.utcnow())
    with Session(engine) as sess:
        job = sess.get(JobRequest, launched[0])
        job.status = "failed"  # Partial refresh stores what was verified.
        sess.add(job)
        sess.commit()

    response = client.get(path, headers={"HX-Request": "true"})
    assert response.headers["cache-control"] == "private, no-store"
    assert "Checking the schedule" not in response.text
    assert "The refresh did not finish" not in response.text
    assert 'data-sega-refresh-result="failure"' in response.text
    assert 'data-sega-refresh-result=' not in client.get(path).text
    assert f'href="/courses/{there.id}/overview"' in response.text
    assert 'href="/assistant"' not in response.text
    assert "Synthetic Student" in response.text and "100001" in response.text
    assert "Roster could not be checked" in response.text and "No registrations" in response.text
    assert "Sports Training" in response.text and "Human Movement" in response.text
    assert set(re.findall(r'data-exam-key="([^"]+)"', response.text)) == set(registrations)
    by_students = client.get(path, params={"sort": "students"}).text
    assert re.findall(r'data-exam-key="([^"]+)"', by_students) == ["20:2", "10:1", "40:2", "30:2"]
    filtered = client.get(path, params={"group": "2ED-B", "subject": "Inglés II", "level": "2",
                                       "major": "LED", "space": "virtual3.uach.mx",
                                       "registrations": "registered", "period": EXTRAORDINARIO}).text
    assert re.findall(r'data-exam-key="([^"]+)"', filtered) == ["10:1"]
    assert "1 of 4 exams" in filtered and "1 verified registration" in filtered
    empty_only = client.get(path, params={"registrations": "empty"}).text
    assert re.findall(r'data-exam-key="([^"]+)"', empty_only) == ["40:2"]
    assert "No exams match these filters." in client.get(path, params={"group": "not listed"}).text
    grades = client.get(f"/courses/{here.id}/grades").text
    assert all(period in grades for period in ("Partial 1", "Partial 2", "Ordinary Final Exam",
                                               "Make-up Exam", "Proficiency Exam"))
    assert "Course Assistant" in grades and f'href="{legacy}"' not in grades
    assert f'href="/special-exams?semester_id={term.id}&amp;group=2ED-B' in grades

    other_client = TestClient(app, follow_redirects=False)
    sign_in(other_client, email=other.email)
    assert other_client.get(legacy).status_code == 404
    assert "Synthetic Student" not in other_client.get("/special-exams").text

    view = {**data, "semester_id": term.id, "major": "LED", "registrations": "registered", "sort": "students"}
    assert client.post(path + "/filters", data={**view, "csrf": "invalid"}).status_code == 403
    assert client.post(path + "/filters", data=view).status_code == 303

    # The navbar opens the account's saved view even from a fresh browser session.
    returning = TestClient(app, follow_redirects=False)
    sign_in(returning, email=owner.email)
    saved = returning.get(path).text
    assert re.findall(r'data-exam-key="([^"]+)"', saved) == ["20:2", "10:1"]
    assert 'value="students" selected' in saved and 'value="LED" selected' in saved
    temporary = returning.get(old_link.headers["location"]).text
    assert re.findall(r'data-exam-key="([^"]+)"', temporary) == ["10:1"]
    assert 'value="students" selected' in returning.get(path).text
    assert 'value="LED" selected' not in other_client.get(path).text

    cleared = returning.post(path + "/filters", data={**view, "intent": "clear"})
    assert cleared.status_code == 303
    reset = client.get(path).text
    assert "Clear filters" not in reset
    assert set(re.findall(r'data-exam-key="([^"]+)"', reset)) == set(registrations)


@pytest.mark.parametrize("status, outcome", [("done", "success"), ("failed", "failure")])
def test_refresh_that_finishes_before_redirect_shows_its_result(sign_in, monkeypatch, exam_courses, status, outcome):
    owner, _, _, _ = exam_courses
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    monkeypatch.setattr(routes, "get_credential", lambda *_: True)
    monkeypatch.setattr(routes.jobs, "launch", lambda job_id, *args, **kwargs: routes.jobs.update(
        job_id, status=status, finished_at=datetime.utcnow()))

    response = client.post("/special-exams/refresh", data={"csrf": routes._csrf(owner.id)})
    assert response.status_code == 303
    board = client.get(response.headers["location"])
    assert f'data-sega-refresh-result="{outcome}"' in board.text
    assert 'data-sega-refresh-result=' not in client.get("/special-exams").text


def test_saved_archive_selection_requires_an_owned_semester(sign_in, exam_courses):
    owner, other, current, (course, _, _) = exam_courses
    with Session(engine, expire_on_commit=False) as sess:
        archive = Semester(name="1997-1", starts_on=date(1997, 1, 1), ends_on=date(1997, 6, 30))
        sess.add(archive)
        sess.flush()
        sess.add(Course(professor_id=owner.id, semester_id=archive.id, subject=course.subject,
                        group_code=course.group_code, level=course.level))
        sess.commit()

    client = TestClient(app, follow_redirects=False)
    sign_in(client, email=other.email)
    data = {"csrf": routes._csrf(other.id), "semester_id": archive.id}
    assert client.post("/special-exams/filters", data=data).status_code == 404

    client.cookies.clear()
    sign_in(client, email=owner.email)
    data["csrf"] = routes._csrf(owner.id)
    response = client.post("/special-exams/filters", data=data)
    assert response.status_code == 303
    board = client.get("/special-exams").text
    assert f'value="{archive.id}" selected' in board
    assert f'href="/special-exams?semester_id={current.id}"' in board
    assert f'value="{current.id}" selected' in client.get(f"/special-exams?semester_id={current.id}").text
    assert f'value="{archive.id}" selected' in client.get("/special-exams").text


def test_activity_mapping_saves_special_periods_and_reuses_their_course_rows(sign_in, exam_courses):
    owner, _, _, (course, sibling, _) = exam_courses
    with Session(engine, expire_on_commit=False) as sess:
        ordinary = Partial(course_id=course.id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        foreign = Partial(course_id=sibling.id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        sess.add_all([ordinary, foreign])
        sess.flush()
        regular = Activity(course_id=course.id, name="Workbook", category="general", partial_id=ordinary.id)
        makeup = Activity(course_id=course.id, name="Examen Extraordinario Inglés I", category="general")
        proficiency = Activity(course_id=course.id, name="Proficiency quiz", category="general")
        sess.add_all([regular, makeup, proficiency])
        sess.commit()

    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    path = f"/courses/{course.id}"
    page = client.get(path + "/activities")
    assert page.status_code == 200
    assert all(f'value="{period}" data-special-period' in page.text for period in (EXTRAORDINARIO, SUFICIENCIA))
    data = {f"partial_{makeup.id}": EXTRAORDINARIO, f"partial_{proficiency.id}": SUFICIENCIA}
    invalid = {**data, f"partial_{regular.id}": str(foreign.id)}
    assert client.post(path + "/mapping", data=invalid).status_code == 422
    assert client.post(path + "/mapping", data=data).status_code == 303
    assert client.post(path + "/mapping", data=data).status_code == 303
    page = client.get(path + "/activities")
    assert all(f'value="{period}" data-special-period selected' in page.text for period in (EXTRAORDINARIO, SUFICIENCIA))

    with Session(engine) as sess:
        partials = list(sess.exec(select(Partial).where(Partial.course_id == course.id)))
        assert len(partials) == 3
        by_period = {item.sega_evaluacion: item for item in partials}
        special = by_period[EXTRAORDINARIO]
        assert sess.get(Activity, makeup.id).partial_id == special.id
        assert sess.get(Activity, proficiency.id).partial_id == by_period[SUFICIENCIA].id
        assert sess.get(Activity, makeup.id).category == "exam"
        assert sess.get(Activity, regular.id).partial_id == ordinary.id
        assert (special.weight_general, special.weight_special, special.weight_exam) == (0, 0, 1)
        assert not list(sess.exec(select(PartialGrade).where(PartialGrade.partial_id == special.id)))
        special_id = special.id

    assert client.post(f"{path}/partial/{special_id}/compute").status_code == 409
    assert "View exam registrations" in client.get(path + "/grades").text
