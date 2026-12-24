"""Taking courses out of MUS+AI (the owner, December 23, 2026: "there is not a straight button to remove my courses").

"Reset Moodle spaces" only decides where courses are looked for. Here a course leaves every list, nothing scheduled in
it runs, a refresh does not bring it back, and what was saved from it goes only when the professor asks.
"""

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

from musai import jobs, my_courses
from musai.config import settings
from musai.db import engine
from musai.mapping import Tile
from musai.models import (Activity, AuditLog, Course, CourseProgram, CourseSchedule, Enrollment, Grade, GradebookMark, JobRequest,
                          Partial, PartialGrade, Professor, ScheduledGradingRun, Student)
from musai.professors import courses_owned_by
from musai.semesters import ensure_current_semester
from musai.web import routes_transfer

EMAIL, OTHER = "removing@uach.mx", "removing.other@uach.mx"
SPACE = "virtual3.uach.mx"


def _clean(sess):
    ids = [p.id for p in sess.exec(select(Professor).where(Professor.email.in_((EMAIL, OTHER))))]
    for course in sess.exec(select(Course).where(Course.professor_id.in_(ids) | Course.removed_by.in_(ids))).all():
        for table in reversed(SQLModel.metadata.sorted_tables):
            links = [link for link in table.foreign_keys if link.column.table is Course.__table__]
            if links:
                my_courses._delete_from(sess, table, links[0].parent == course.id)
        sess.delete(course)
    for job in sess.exec(select(JobRequest).where(JobRequest.requested_by.in_((EMAIL, OTHER)))):
        sess.delete(job)
    for student in sess.exec(select(Student).where(Student.matricula.in_(("880001", "880002")))):
        sess.delete(student)
    sess.commit()


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Two courses of one professor, each with grades, and one student who is in both. The second professor has the
    same group code in another Moodle course."""
    monkeypatch.setattr(settings, "app_base_url", "https://musai-uach.example")
    with Session(engine, expire_on_commit=False) as sess:
        _clean(sess)
        people = []
        for email in (EMAIL, OTHER):
            person = sess.exec(select(Professor).where(Professor.email == email)).first() or Professor(
                email=email, full_name="Colleague R", access="approved")
            sess.add(person)
            sess.commit()
            people.append(person)
        term = ensure_current_semester(sess)
        both, only = Student(matricula="880001", full_name="In Both"), Student(matricula="880002", full_name="Only First")
        sess.add_all([both, only])
        sess.flush()
        courses = []
        for number, owner in ((7001, people[0]), (7002, people[0]), (7003, people[1])):
            course = Course(professor_id=owner.id, semester_id=term.id, subject="INGLES I", level=1, group_code=f"1-RM-{number}",
                            moodle_course_id=str(number), moodle_server=SPACE, gradebook_ingested_at=datetime.utcnow())
            sess.add(course)
            sess.flush()
            partial = Partial(course_id=course.id, name="Parcial 1", sega_evaluacion="1")
            sess.add(partial)
            sess.flush()
            activity = Activity(course_id=course.id, partial_id=partial.id, name="Tarea 1", category="general")
            sess.add(activity)
            sess.flush()
            for student in (both, only) if number == 7001 else (both,):
                sess.add_all([Enrollment(student_id=student.id, course_id=course.id),
                              Grade(student_id=student.id, activity_id=activity.id, value=80, source="moodle_csv"),
                              GradebookMark(student_id=student.id, activity_id=activity.id, value=90, professor_id=owner.id, origin="typed"),
                              PartialGrade(student_id=student.id, partial_id=partial.id, value_0_10=8, sega_value=8)])
            sess.add_all([CourseProgram(course_id=course.id, graduate=False), CourseSchedule(course_id=course.id),
                          JobRequest(kind="content_assistant", requested_by=owner.email, status="done",
                                     params_json=json.dumps({"target": course.id, "prompt": "¿Cuántos aprobaron?"}))])
            courses.append(course)
        sess.commit()
        yield {"me": people[0], "other": people[1], "courses": courses}
        sess.rollback()
        _clean(sess)


@pytest.fixture
def client(sign_in, world):
    from musai.web.app import app

    return sign_in(TestClient(app, follow_redirects=False), email=EMAIL, name="Colleague R")


def mine(world):
    with Session(engine) as sess:
        return [course.moodle_course_id for course in courses_owned_by(sess, world["me"].id)]


def course(number):
    with Session(engine) as sess:
        return sess.exec(select(Course).where(Course.moodle_course_id == str(number), Course.moodle_server == SPACE)).one()


def rows(model, *where):
    with Session(engine) as sess:
        return len(sess.exec(select(model).where(*where)).all())


def test_the_page_lists_them_by_space_and_the_home_page_leads_there(client):
    page = client.get("/settings?tab=courses").text
    assert "1-RM-7001" in page and "1-RM-7002" in page and "1-RM-7003" not in page and SPACE in page
    assert '"/settings?tab=courses"' in client.get("/").text and "/settings?tab=courses" in client.get("/settings?tab=moodle").text


def test_a_removed_course_leaves_everything_and_keeps_its_data(client, world):
    first = world["courses"][0].id
    answer = client.post("/settings/courses/remove", data={"course": [first]})
    assert answer.status_code == 303 and "tab=courses&notice=" in answer.headers["location"]
    assert mine(world) == ["7002"]
    assert client.get(f"/courses/{first}").status_code == 404
    assert "1-RM-7001" not in client.get("/").text
    page = client.get("/settings?tab=courses").text
    assert f"/settings/courses/{first}/back" in page and f"/settings/courses/{first}/forget" in page
    assert rows(Enrollment, Enrollment.course_id == first) == 2

    client.post(f"/settings/courses/{first}/back")
    assert mine(world) == ["7001", "7002"] and client.get(f"/courses/{first}").status_code == 200
    with Session(engine) as sess:
        done = [entry.action for entry in sess.exec(select(AuditLog).where(AuditLog.target == f"course:{first}").order_by(AuditLog.id))]
    assert done[-2:] == ["course_removed", "course_brought_back"]


def test_forgetting_deletes_all_of_it_and_nothing_else(client, world):
    first, second, theirs = (course.id for course in world["courses"])
    client.post("/settings/courses/remove", data={"course": [first], "forget": "yes"})
    with Session(engine) as sess:
        for table in SQLModel.metadata.sorted_tables:
            for link in table.foreign_keys:
                if link.column.table is Course.__table__:
                    assert not sess.execute(select(table).where(link.parent == first)).first(), table.name
        assert not sess.exec(select(Student).where(Student.matricula == "880002")).first(), "only in the forgotten course"
        assert sess.exec(select(Student).where(Student.matricula == "880001")).first(), "still in two others"
    for kept in (second, theirs):
        assert rows(Enrollment, Enrollment.course_id == kept) == 1 and rows(Grade, Grade.activity_id.in_(
            select(Activity.id).where(Activity.course_id == kept))) == 1
        assert rows(GradebookMark, GradebookMark.activity_id.in_(select(Activity.id).where(Activity.course_id == kept))) == 1
    assert rows(JobRequest, JobRequest.requested_by == EMAIL) == 1 and rows(JobRequest, JobRequest.requested_by == OTHER) == 1
    assert course(7001).gradebook_ingested_at is None

    client.post(f"/settings/courses/{first}/back")
    assert rows(Partial, Partial.course_id == first) == 3, "back as a course just brought from Moodle"


def test_nobody_touches_a_colleagues_course(client, world):
    theirs = world["courses"][2].id
    client.post("/settings/courses/remove", data={"course": [theirs], "forget": "yes"})
    assert course(7003).professor_id == world["other"].id and rows(Enrollment, Enrollment.course_id == theirs) == 1
    with Session(engine) as sess:
        my_courses.remove(sess, sess.get(Professor, world["other"].id), sess.get(Course, theirs))
    assert client.post(f"/settings/courses/{theirs}/back").status_code == 404
    assert client.post(f"/settings/courses/{theirs}/forget").status_code == 404
    assert rows(Enrollment, Enrollment.course_id == theirs) == 1


def test_a_course_in_use_can_only_be_removed_first(client, world):
    assert client.post(f"/settings/courses/{world['courses'][0].id}/forget").status_code == 404, "it is not out yet"
    assert rows(Enrollment, Enrollment.course_id == world["courses"][0].id) == 2


def test_its_scheduled_work_is_cancelled(world):
    first = world["courses"][0]
    with Session(engine) as sess:
        partial = sess.exec(select(Partial).where(Partial.course_id == first.id)).first()
        soon = datetime.utcnow() + timedelta(days=2)
        sess.add(ScheduledGradingRun(professor_id=world["me"].id, course_id=first.id, partial_id=partial.id, phase="original", due_at=soon,
                                     original_deadline=soon, scope={"activities": []}, state="scheduled", auto_sega=False))
        sess.commit()
        assert my_courses.remove(sess, sess.get(Professor, world["me"].id), sess.get(Course, first.id)) == 1
        assert sess.exec(select(ScheduledGradingRun.state).where(ScheduledGradingRun.course_id == first.id)).one() == "cancelled"


def test_not_while_something_runs_in_it(client, world, monkeypatch):
    monkeypatch.setitem(jobs._writing, world["courses"][0].id, 1)
    where = client.post("/settings/courses/remove", data={"course": [world["courses"][0].id]}).headers["location"]
    assert "error=" in where and mine(world) == ["7001", "7002"]


def _refresh(world, monkeypatch, *numbers):
    tiles = [Tile(idc=str(number), server=SPACE, raw=f"INGLES I 1-RM-{number}", subject="INGLES I", group_code=f"1-RM-{number}",
                  cycle="", level=1, direct=True) for number in numbers]
    monkeypatch.setattr(routes_transfer.mapping, "read_tiles", lambda *_, **__: tiles)
    monkeypatch.setattr(routes_transfer.jobs, "update", lambda *_, **__: None)
    with Session(engine) as sess:
        term = ensure_current_semester(sess)
        return routes_transfer._map_work(1, world["me"].id, term.id, term.name, source=SPACE)


def test_a_refresh_does_not_bring_it_back(client, world, monkeypatch):
    client.post("/settings/courses/remove", data={"course": [world["courses"][0].id], "forget": "yes"})
    result = _refresh(world, monkeypatch, 7001, 7002)
    assert result["ok"] and result["removed"] == 1 and result["created"] == 0 and mine(world) == ["7002"]
    assert all(other["idc"] != "7001" for other in result["others"])
