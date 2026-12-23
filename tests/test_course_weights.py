"""Configure percentages, map activities, and compute grades through the professor cockpit."""

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.db import engine
from musai.grading import weights
from musai.grading.matrix import build_grade_matrix
from musai.models import Activity, Course, CourseGradeWeights, Enrollment, Grade, Partial, PartialGrade, Student
from musai.sega_periods import EXTRAORDINARIO
from musai.web import activity_views


@pytest.fixture
def weighted_course(my_course, sign_in):
    from musai.web.app import app

    professor_id, course_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        sample = sess.get(Course, course_id)
        course = Course(semester_id=sample.semester_id, professor_id=professor_id, subject="Weights",
                        group_code="WEIGHTS-TEST", level=1, moodle_course_id="581")
        sess.add(course)
        sess.flush()
        partial = Partial(course_id=course.id, name="Partial 1", sega_evaluacion="PARCIAL 1")
        student = Student(full_name="Weights Fixture", matricula=str(684215000 + course.id))
        sess.add_all([partial, student])
        sess.flush()
        sess.add(Enrollment(course_id=course.id, student_id=student.id))
        activities = []
        for name, value in [("Project", 90), ("Exam", 85), ("Practice A", 20), ("Practice B", 100)]:
            activity = Activity(course_id=course.id, name=name, category="general", moodle_cmid=501 + len(activities))
            sess.add(activity)
            sess.flush()
            sess.add(Grade(student_id=student.id, activity_id=activity.id, value=value))
            activities.append(activity.id)
        sess.commit()
    client = sign_in(TestClient(app))
    return client, course.id, partial.id, activities, activity_views.csrf(professor_id, course.id, "weights")


def test_custom_categories_and_default_are_used_in_gradebook(weighted_course):
    client, course_id, period, activities, token = weighted_course
    base = f"/courses/{course_id}"
    form = {"period": str(period), "csrf": token}
    assert client.get(base + "/weights").status_code == 200
    assert client.post(base + "/weights/categories", data={**form, "name": "Projects"}).status_code == 200
    assert client.post(base + "/weights/categories", data={**form, "name": "Exams"}).status_code == 200
    with Session(engine) as sess:
        setup = sess.get(CourseGradeWeights, course_id)
        project, exam = setup.categories
    assert client.post(base + "/weights", data={**form, f"weight_{project}": "60",
                                                 f"weight_{exam}": "41"}).status_code == 422
    assert client.post(base + "/weights", data={**form, "weight_category-other-course": "1"}).status_code == 422
    assert client.post(base + "/weights", data={**form, "csrf": "forged"}).status_code == 403
    assert client.post(base + "/weights", data={**form, f"weight_{project}": "30",
                                                 f"weight_{exam}": "40"}).status_code == 200
    page = client.get(base + "/activities")
    assert "Projects" in page.text and "Manage weights" in page.text
    mapping = {f"partial_{activity}": period for activity in activities}
    mapping.update({f"category_{activity}": category for activity, category in
                    zip(activities, [project, exam, "default", "default"])})
    assert client.post(base + "/mapping", data={**mapping, f"category_{activities[0]}": "category-other-course"},
                       follow_redirects=False).status_code == 422
    assert client.post(base + "/mapping", data=mapping, follow_redirects=False).status_code == 303

    with Session(engine) as sess:
        matrix = build_grade_matrix(sess, sess.get(Course, course_id))
        assert matrix["partial_blocks"][0]["weights"][weights.DEFAULT] == pytest.approx(.30)
        assert matrix["matrix_rows"][0]["partials"][0]["exact"] == 7.9
    assert "Projects" in client.get(base + "/grades/matrix").text
    assert client.post(f"{base}/partial/{period}/compute", follow_redirects=False).status_code == 303
    with Session(engine) as sess:
        grade = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period)).one()
        assert grade.value_0_10 == 7.9
    assert client.post(base + "/weights", data={**form, f"weight_{project}": "60",
                                                 f"weight_{exam}": "40"}).status_code == 200
    assert "Activities in Default count for 0%" in client.get(base + "/weights").text
    preview = client.get(base + f"/grades/sega-preview?period_id={period}")
    assert "Recompute grades to use the current marks, weights" in preview.text
    assert "Weights Fixture" not in preview.text


def test_a_refused_save_never_waits_for_its_own_write(weighted_course):
    """The page of a refused save is drawn while its write is open. Drawing any page also wrote "last seen",
    so weights over 100% took 30 seconds to say so."""
    from time import monotonic

    from sqlalchemy import event

    client, course_id, period, activities, token = weighted_course
    base, form = f"/courses/{course_id}/weights", {"period": str(period), "csrf": token}
    assert client.get(base).status_code == 200
    writes = []
    note = lambda conn, cursor, statement, *_: statement.lstrip()[:6] in ("UPDATE", "INSERT") and writes.append(statement)
    event.listen(engine, "before_cursor_execute", note)
    try:
        assert client.get(base).status_code == 200 and writes == []  # looking at a page writes nothing
        started = monotonic()
        refused = client.post(base, data={**form, "weight_default": "101"})
        assert refused.status_code == 422 and monotonic() - started < 10
        assert not [statement for statement in writes if "professor" in statement.split("SET")[0]]
    finally:
        event.remove(engine, "before_cursor_execute", note)


def test_default_only_and_special_period_configuration(weighted_course, monkeypatch):
    from musai.grading import sega_preview

    client, course_id, period, activities, token = weighted_course
    base = f"/courses/{course_id}"
    default_mapping = {f"partial_{activity}": period for activity in activities}
    assert client.post(base + "/mapping", data=default_mapping, follow_redirects=False).status_code == 303
    with Session(engine) as sess:
        matrix = build_grade_matrix(sess, sess.get(Course, course_id))
        assert matrix["partial_blocks"][0]["weights"] == {"default": 1.0}
        assert matrix["matrix_rows"][0]["partials"][0]["exact"] == 7.4
    assert client.post(f"{base}/partial/{period}/compute", follow_redirects=False).status_code == 303
    assert client.post(base + "/mapping", data={f"partial_{activity}": "unassigned" for activity in activities},
                       follow_redirects=False).status_code == 303
    assert "Recompute grades to use the current marks, weights" in client.get(
        base + f"/grades/sega-preview?period_id={period}").text
    form = {"period": EXTRAORDINARIO, "csrf": token}
    assert client.post(base + "/weights/categories", data={**form, "name": "Make-up exam"}).status_code == 200
    with Session(engine) as sess:
        exam = next(iter(sess.get(CourseGradeWeights, course_id).categories))
    assert client.post(base + "/weights", data={**form, f"weight_{exam}": "60"}).status_code == 200
    assert client.post(base + "/mapping", data={f"partial_{activities[0]}": EXTRAORDINARIO,
                                                f"category_{activities[0]}": exam,
                                                f"partial_{activities[2]}": EXTRAORDINARIO,
                                                f"category_{activities[2]}": "default"}).status_code == 200
    with Session(engine) as sess:
        special = sess.exec(select(Partial).where(Partial.course_id == course_id,
                                                  Partial.sega_evaluacion == EXTRAORDINARIO)).one()
        activity = sess.get(Activity, activities[0])
        assert activity.category == exam
        assert activity.partial_id == special.id
        monkeypatch.setattr(sega_preview, "_special_rosters", lambda *_: {EXTRAORDINARIO: [{
            "current": True, "date": "12/12/2026",
            "students": [{"name": "Weights Fixture", "matricula": str(684215000 + course_id)},
                         {"name": "No official marks", "matricula": "65463628"}],
        }]})
        previews = sega_preview.periods(sess, sess.get(Course, course_id), [special],
                                        list(sess.exec(select(Activity).where(Activity.course_id == course_id))))
        assert [student["grade"] for student in previews[0]["students"]] == [None, 6.2]


def test_partial_edits_say_why_nothing_was_saved(weighted_course):
    """Codex, December 19: a row is ready to adjust only once recomputed, and a refusal is named."""
    client, course_id, period, activities, _ = weighted_course
    base = f"/courses/{course_id}"
    assert client.post(base + "/mapping", data={f"partial_{activity}": period for activity in activities},
                       follow_redirects=False).status_code == 303
    with Session(engine) as sess:
        student = sess.exec(select(Enrollment).where(Enrollment.course_id == course_id)).first().student_id
    page = client.get(f"{base}/partial/{period}").text
    assert 'data-partial-editable="false"' in page and "data-partial-not-ready" in page

    override = client.post(f"{base}/partial/{period}/override", data={"student_id": student, "final": "9"},
                           follow_redirects=False)
    assert override.headers["location"].endswith("?refused=recompute")
    assert 'data-partial-refused="recompute"' in client.get(override.headers["location"]).text

    assert client.post(f"{base}/partial/{period}/compute", follow_redirects=False).status_code == 303
    assert 'data-partial-editable="true"' in client.get(f"{base}/partial/{period}").text
    assert client.post(f"{base}/partial/{period}/extra", data={"student_id": student, "extra": "1,5"},
                       follow_redirects=False).headers["location"] == f"{base}/partial/{period}"
    for typo in ("abc", "nan", "inf"):
        for path, field in (("extra", "extra"), ("override", "final")):
            refused = client.post(f"{base}/partial/{period}/{path}", data={"student_id": student, field: typo},
                                  follow_redirects=False)
            assert refused.headers["location"].endswith("?refused=invalid")
    with Session(engine) as sess:
        grade = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period)).one()
        assert grade.extra_points == 1.5 and grade.curve_mode != "manual"  # the typos changed nothing
    assert "data-partial-refused" not in client.get(f"{base}/partial/{period}?refused=other").text


def test_a_grade_changed_after_its_sega_check_needs_a_new_check(weighted_course):
    """A grade by hand, extra credit or a cleared curve that changes the SEGA value resets "dry_run_ok"."""
    client, course_id, period, activities, _ = weighted_course
    base = f"{'/courses/'}{course_id}/partial/{period}"
    assert client.post(f"/courses/{course_id}/mapping", data={f"partial_{a}": period for a in activities},
                       follow_redirects=False).status_code == 303
    assert client.post(base + "/compute", follow_redirects=False).status_code == 303

    def status(mark=None):
        with Session(engine) as sess:
            row = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period)).one()
            if mark:
                row.sega_status = mark
                sess.add(row)
                sess.commit()
            return row.sega_status, row.student_id, row.sega_value

    _, student, value = status("dry_run_ok")
    same = f"{value:.1f}"
    assert client.post(base + "/override", data={"student_id": student, "final": same}, follow_redirects=False)
    assert status()[0] == "dry_run_ok"  # same SEGA value: the check still holds
    for path, form in (("override", {"final": "9.9"}), ("extra", {"extra": "0.1"}), ("curve/clear", {})):
        status("dry_run_ok")
        assert client.post(f"{base}/{path}", data={"student_id": student, **form}, follow_redirects=False)
        assert status()[0] == "none", path
