"""Ingesting a course that has students but NO activities yet.

This is the shape of every course at the start of a semester, before the professor
restores content into it. The original ingest built its student list from the grade rows,
so an empty gradebook ingested zero students — the roster was parsed and then ignored.
The fixture is a real export pulled from 1-LED-A (idc 9023) on 2026-08-06.
"""

from datetime import date
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from sqlalchemy.pool import StaticPool

from musai.grading.ingest import ingest_gradebook
from musai.models import Activity, Course, Enrollment, Grade, Semester, Student

FIXTURE = Path(__file__).parent.parent / "samples" / "empty_course_roster_only.ods"


@pytest.fixture
def course_session():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        sem = Semester(name="2026-2", starts_on=date(2026, 8, 10),
                       ends_on=date(2026, 12, 18), is_active=True)
        s.add(sem)
        s.flush()
        course = Course(semester_id=sem.id, subject="Inglés I", level=1,
                        group_code="1-LED-A", moodle_course_id="9023")
        s.add(course)
        s.flush()
        yield s, course


@pytest.mark.skipif(not FIXTURE.exists(), reason="roster-only fixture not present")
def test_students_are_ingested_from_an_activity_less_course(course_session):
    sess, course = course_session
    counts = ingest_gradebook(sess, course, FIXTURE)
    sess.commit()

    students = sess.exec(select(Student)).all()
    assert len(students) == 3, "roster was parsed but the students were dropped"
    assert counts["students_new"] == 3
    assert counts["enrollments_new"] == 3
    assert counts["activities_new"] == 0
    assert counts["grades_new"] == 0

    # Real names, not matrícula placeholders.
    names = sorted(s.full_name for s in students)
    assert all(not n.isdigit() for n in names)
    assert any("CARAVEO" in n for n in names)


@pytest.mark.skipif(not FIXTURE.exists(), reason="roster-only fixture not present")
def test_enrollments_land_on_the_right_course(course_session):
    sess, course = course_session
    ingest_gradebook(sess, course, FIXTURE)
    sess.commit()

    enrollments = sess.exec(select(Enrollment)).all()
    assert len(enrollments) == 3
    assert {e.course_id for e in enrollments} == {course.id}


@pytest.mark.skipif(not FIXTURE.exists(), reason="roster-only fixture not present")
def test_reingest_is_idempotent(course_session):
    """A re-fetch during the semester must not duplicate students or enrollments."""
    sess, course = course_session
    ingest_gradebook(sess, course, FIXTURE)
    sess.commit()
    second = ingest_gradebook(sess, course, FIXTURE)
    sess.commit()

    assert second["students_new"] == 0
    assert second["enrollments_new"] == 0
    assert len(sess.exec(select(Student)).all()) == 3
    assert len(sess.exec(select(Enrollment)).all()) == 3
    assert len(sess.exec(select(Activity)).all()) == 0
    assert len(sess.exec(select(Grade)).all()) == 0


@pytest.mark.skipif(not FIXTURE.exists(), reason="roster-only fixture not present")
def test_reingest_removes_only_stale_course_enrollments(course_session):
    """A withdrawal leaves history behind but no longer participates in this course."""
    sess, course = course_session
    stale = Student(matricula="999999", full_name="Withdrawn Student")
    other_course = Course(semester_id=course.semester_id, subject="Inglés II", level=2,
                          group_code="2-LED-A", moodle_course_id="9998")
    sess.add(stale)
    sess.add(other_course)
    sess.flush()
    sess.add(Enrollment(student_id=stale.id, course_id=course.id))
    sess.add(Enrollment(student_id=stale.id, course_id=other_course.id))
    sess.commit()

    counts = ingest_gradebook(sess, course, FIXTURE)
    sess.commit()

    assert counts["enrollments_removed"] == 1
    assert sess.exec(select(Enrollment).where(
        Enrollment.student_id == stale.id,
        Enrollment.course_id == course.id,
    )).first() is None
    assert sess.exec(select(Enrollment).where(
        Enrollment.student_id == stale.id,
        Enrollment.course_id == other_course.id,
    )).first() is not None
    assert sess.get(Student, stale.id) is not None


def test_scoped_moodle_grades_leave_other_activities_and_course_roster_untouched(course_session, tmp_path):
    sess, course = course_session
    source = tmp_path / "grades.csv"
    source.write_text("Nombre,Apellido(s),Número de ID,Examen:Selected (Porcentaje),Tarea:Other (Porcentaje),Tarea:New (Porcentaje)\n"
                      "Test,Student,900001,85%,50%,99%\n", encoding="utf-8")
    student = Student(matricula="900001", full_name="Test Student")
    absent = Student(matricula="900002", full_name="Absent Student")
    selected = Activity(course_id=course.id, name="Selected", moodle_item_name="Selected", category="exam")
    other = Activity(course_id=course.id, name="Other", moodle_item_name="Other", category="general")
    sess.add_all([student, absent, selected, other])
    sess.flush()
    sess.add_all([Enrollment(student_id=absent.id, course_id=course.id),
                  Grade(activity_id=other.id, student_id=student.id, value=100, source="moodle_csv")])

    counts = ingest_gradebook(sess, course, source, activity_ids={selected.id})
    sess.commit()

    assert counts["matched_activity_ids"] == [selected.id]
    assert {grade.activity_id: grade.value for grade in sess.exec(select(Grade))} == {selected.id: 85, other.id: 100}
    assert {activity.name for activity in sess.exec(select(Activity))} == {"Selected", "Other"}
    assert [row.student_id for row in sess.exec(select(Enrollment))] == [absent.id]
    assert course.gradebook_ingested_at is None
