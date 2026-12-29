"""The whole-course grade matrix is a faithful, read-only view of the grade engine."""

from datetime import date, datetime
import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from musai.db import engine
from musai.grading import sega_preview
from musai.grading.matrix import build_grade_matrix
from musai.models import (Activity, Course, Enrollment, Grade, Partial, Professor, Semester,
                          Student)
from musai.sega_periods import EXTRAORDINARIO


def test_matrix_uses_real_weights_and_calls_the_third_period_partial_3(session):
    """The UI groups all three periods without renaming the SEGA integration value."""
    semester = Semester(name="matrix-test-2026", starts_on=date(2026, 8, 1),
                        ends_on=date(2026, 12, 1))
    professor = Professor(email="matrix-test@uach.mx", full_name="Matrix Test")
    session.add(semester)
    session.add(professor)
    session.commit()
    session.refresh(semester)
    session.refresh(professor)

    course = Course(semester_id=semester.id, professor_id=professor.id, subject="Matrix",
                    level=1, group_code="MATRIX-TEST")
    session.add(course)
    session.commit()
    session.refresh(course)

    special = Partial(course_id=course.id, name=EXTRAORDINARIO, sega_evaluacion=EXTRAORDINARIO)
    session.add(special)
    session.flush()
    session.add(Activity(course_id=course.id, partial_id=special.id, name="Make-up quiz", category="exam"))

    partials = []
    for index, name in enumerate(("Partial 1", "Partial 2", "Final Ordinary Exam"), start=1):
        partial = Partial(course_id=course.id, name=name,
                          sega_evaluacion=f"MATRIX EVALUATION {index}")
        session.add(partial)
        partials.append(partial)
    session.commit()
    for partial in partials:
        session.refresh(partial)

    activities = []
    for partial_index, partial in enumerate(partials):
        categories = ("general", "general", "special", "exam") if partial_index == 0 \
            else ("general", "special", "exam")
        for activity_index, category in enumerate(categories):
            activity = Activity(course_id=course.id, partial_id=partial.id,
                                name=f"P{partial_index + 1} {category} {activity_index}",
                                category=category)
            session.add(activity)
            activities.append((partial_index, activity))
    student = Student(matricula="987654", full_name="Ada Matrix")
    session.add(student)
    session.commit()
    session.refresh(student)
    session.add(Enrollment(course_id=course.id, student_id=student.id))

    period_values = (80.0, 90.0, 100.0)
    for partial_index, activity in activities:
        session.refresh(activity)
        session.add(Grade(student_id=student.id, activity_id=activity.id,
                          value=period_values[partial_index],
                          graded_at=datetime(2026, 8, 20, 12, 0)))
    session.commit()

    matrix = build_grade_matrix(session, course)

    assert matrix["partial_blocks"][2]["display_name"] == "Partial 3"
    assert matrix["partial_blocks"][2]["partial"].name == "Final Ordinary Exam"
    assert matrix["partial_blocks"][0]["activities"][0]["effective_weight_pct"] == \
        pytest.approx(30.0)  # two general activities share the 60% bucket
    assert matrix["matrix_rows"][0]["email"] == "a987654@uach.mx"
    assert [p["final"] for p in matrix["matrix_rows"][0]["partials"]] == [8.0, 9.0, 10.0]
    assert matrix["matrix_rows"][0]["course_final"] == pytest.approx(9.1)

    def recorded(lang):
        found = build_grade_matrix(session, course, lang=lang)
        return (found["partial_blocks"][0]["activities"][0]["last_recorded_label"],
                found["matrix_rows"][0]["partials"][0]["cells"][0]["recorded_label"])
    assert recorded("en") == ("20 Aug 2026 · 06:00",) * 2  # noon UTC, on the campus clock
    assert recorded("es") == ("20 ago 2026 · 06:00",) * 2


def test_existing_grades_page_links_to_the_additive_experiment(sign_in, my_course):
    from musai.web.app import app

    _professor_id, course_id = my_course
    client = sign_in(TestClient(app))

    grades = client.get(f"/courses/{course_id}/grades")
    matrix = client.get(f"/courses/{course_id}/grades/matrix")

    assert grades.status_code == 200
    assert f'href="/courses/{course_id}/grades/matrix"' in grades.text
    assert matrix.status_code == 200
    assert f'href="/courses/{course_id}/grades"' in matrix.text


def test_gradebook_views_filters_and_standalone_exam_order(sign_in, my_course, monkeypatch):
    from musai.web.app import app

    professor_id, sample_course_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        sample = sess.get(Course, sample_course_id)
        course = Course(semester_id=sample.semester_id, professor_id=professor_id,
                        subject="Gradebook fixture", level=1, group_code="SHEET-TEST")
        sess.add(course)
        sess.flush()
        codes = ("PARCIAL 1", "PARCIAL 2", "EXAMEN FINAL ORDINARIO", EXTRAORDINARIO)
        partials = [Partial(course_id=course.id, name=code, sega_evaluacion=code,
                            weight_general=0, weight_special=0, weight_exam=1) for code in codes]
        ana = Student(full_name="Ana Gradebook", matricula=str(7700100 + course.id))
        zoe = Student(full_name="Zoe Gradebook", matricula=str(7700200 + course.id))
        sess.add_all([*partials, ana, zoe])
        sess.flush()
        sess.add_all([Enrollment(course_id=course.id, student_id=student.id) for student in (ana, zoe)])
        activities = [Activity(course_id=course.id, partial_id=partial.id, name=f"Sheet quiz {i}",
                               category="exam", moodle_modname="quiz", moodle_cmid=9500 + i)
                      for i, partial in enumerate(partials, 1)]
        optional = Activity(course_id=course.id, partial_id=partials[0].id,
                            name="Unweighted practice", category="general")
        sess.add_all([*activities, optional])
        sess.flush()
        for activity, ana_score, zoe_score in zip(activities, (80, 70, 90, 95), (98, 80, 98, 100)):
            sess.add_all([Grade(student_id=ana.id, activity_id=activity.id, value=ana_score),
                          Grade(student_id=zoe.id, activity_id=activity.id, value=zoe_score)])
        sess.commit()

    monkeypatch.setattr(sega_preview, "_special_rosters", lambda *_: {EXTRAORDINARIO: [{
        "current": True, "date": "12/12/2026", "students": [{"matricula": ana.matricula, "name": ana.full_name}],
    }]})
    client = sign_in(TestClient(app))
    url = f"/courses/{course.id}/grades"
    first = f"period-{partials[0].id}"

    def body(page):
        assert page.status_code == 200
        return page.text.split("<tbody>", 1)[1].split("</tbody>", 1)[0]

    summary = client.get(url)
    assert "Ordinary Final Exam" in summary.text
    assert "Sheet quiz 1" not in summary.text
    assert 'data-pin="student" aria-pressed="true"' in summary.text
    assert 'data-pin="id" aria-pressed="true"' in summary.text
    summary_body = body(summary)
    assert "9.5" in summary_body and "10.0" not in summary_body
    assert "course-final" not in summary_body

    period = client.get(url, params={"view": first})
    assert "Sheet quiz 1" in period.text
    assert "Sheet quiz 2" not in period.text and "Unweighted practice" not in period.text
    detailed = client.get(url, params={"view": "detailed"})
    assert "Unweighted practice" in detailed.text
    detailed_body = body(detailed)
    columns = re.findall(r'data-column="([^"]+)"', detailed_body.split("</tr>", 1)[0])
    assert columns[-3:] == ["course-final", "extraordinario", "suficiencia"]
    assert columns.index(f"activity-{activities[0].id}") < columns.index(first)
    assert re.search(r'data-column="course-final"[^>]*>\s*8\.1', detailed_body)

    sorted_rows = body(client.get(url, params={"sort": first, "direction": "desc"}))
    assert sorted_rows.index("Zoe Gradebook") < sorted_rows.index("Ana Gradebook")
    missing = body(client.get(url, params={"grade": "extraordinario", "status": "missing"}))
    assert "Zoe Gradebook" in missing and "Ana Gradebook" not in missing
    searched = body(client.get(url, params={"q": ana.matricula}))
    assert "Ana Gradebook" in searched and "Zoe Gradebook" not in searched
