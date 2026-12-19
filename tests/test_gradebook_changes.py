"""Manual and offline marks share the course Gradebook and its SEGA preview."""

from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest
from sqlmodel import Session, select

from musai.db import engine
from musai.grading import sega_preview
from musai.models import (Activity, Course, Enrollment, Grade, GradebookMark,
                          Partial, Student)
from musai.web import activity_views, routes_content


@pytest.fixture
def gradebook(my_course, sign_in):
    from musai.web.app import app

    professor_id, existing_course_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        existing = sess.get(Course, existing_course_id)
        course = Course(professor_id=professor_id, semester_id=existing.semester_id, group_code="GB-TEST",
                        subject="English II", level=1, moodle_server="virtual3", moodle_course_id="555")
        sess.add(course)
        sess.flush()
        period = Partial(course_id=course.id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        first = (sess.exec(select(Student).where(Student.matricula == "010420")).first()
                 or Student(full_name="Ada Filter", matricula="010420"))
        second = (sess.exec(select(Student).where(Student.matricula == "010421")).first()
                  or Student(full_name="Grace Other", matricula="010421"))
        sess.add_all([period, first, second])
        sess.flush()
        activity = Activity(course_id=course.id, partial_id=period.id, name="Classwork", category="default",
                            moodle_item_name="Classwork", moodle_cmid=77, moodle_modname="assign")
        sess.add(activity)
        sess.flush()
        for student in (first, second):
            sess.add(Enrollment(course_id=course.id, student_id=student.id))
            sess.add(Grade(activity_id=activity.id, student_id=student.id, value=80))
        sess.commit()
    return sign_in(TestClient(app)), professor_id, course.id, period.id, activity.id


def test_local_mark_persists_with_history_and_keeps_the_moodle_grade(gradebook):
    client, professor, course, period, activity = gradebook
    base = f"/courses/{course}"
    token = activity_views.csrf(professor, course, "gradebook")
    created = client.post(base + "/activities/outside-moodle",
                          data={"name": "Cultural event", "period": period, "category": "default",
                                "bonus": 1, "csrf": token}, follow_redirects=False)
    assert created.status_code == 303
    assert "Cultural event" in client.get(base + "/activities").text
    assert "Cultural event" in client.get(base + "/grades?view=detailed").text
    with Session(engine) as sess:
        local_id = sess.exec(select(Activity.id).where(Activity.course_id == course,
                             Activity.moodle_modname == "gradebook")).one()
    payload = {"csrf": token, "marks": [
        {"activity": local_id, "matricula": "010420", "expected": [None, None], "value": 100},
        {"activity": activity, "matricula": "010420", "expected": [80, None], "value": 85},
    ]}
    assert client.post(base + "/grades/marks", json=payload).json() == {"saved": 2}
    assert client.post(base + "/grades/marks", json=payload).json() == {"saved": 0}
    history = client.get(base + f"/grades/marks/{activity}/010420").json()
    assert [(row["previous"], row["value"]) for row in history] == [(80, 85)]
    with Session(engine) as sess:
        activity_marks = sess.exec(select(Grade).where(Grade.activity_id == activity)).all()
        assert [row.value for row in activity_marks] == [80, 80]
        periods = [sess.get(Partial, period)]
        mapped = list(sess.exec(select(Activity).where(Activity.course_id == course)))
        preview = sega_preview.periods(sess, sess.get(Course, course), periods, mapped)[0]
        assert [student["grade"] for student in preview["students"]] == [9.5, 8]


def test_workbook_round_trip_uses_filter_and_requires_confirmation(gradebook):
    client, professor, course, period, activity = gradebook
    base = f"/courses/{course}"
    token = activity_views.csrf(professor, course, "gradebook")
    response = client.get(base + "/grades/download.xlsx?view=summary&q=Ada")
    assert response.status_code == 200
    book = load_workbook(BytesIO(response.content))
    grid, marks = book["Gradebook"], book["Marks"]
    assert (grid["B2"].value, grid["B3"].value, grid["B4"].value) == ("virtual3.uach.mx", "GB-TEST", "English II")
    assert marks["B11"].value == "010420" and marks["B12"].value is None
    assert grid["C11"].data_type == "f" and grid["C11"].fill.fgColor.rgb != grid["D11"].fill.fgColor.rgb
    assert any(cell.data_type == "f" and "SUMPRODUCT" in cell.value for cell in grid[11])

    def upload(workbook):
        stream = BytesIO()
        workbook.save(stream)
        return client.post(base + "/grades/upload", data={"csrf": token},
                           files={"workbook": ("Gradebook.xlsx", stream.getvalue())}, follow_redirects=False)

    assert "There are no Gradebook changes to save." in upload(book).text
    marks["C11"] = 83
    marks["D4"] = "Parcial 1"
    marks["D5"] = "Default"
    marks["D6"] = 20
    marks["D10"] = "Offline project"
    marks["D11"] = 100
    marks["A12"] = "Offline Student"
    marks["B12"] = "010422"
    marks["C12"] = 70
    marks["D12"] = 90
    proposed = upload(book)
    assert proposed.status_code == 303, proposed.text
    location = proposed.headers["Location"]
    preview = client.get(location)
    assert "Offline project" in preview.text and "Offline Student" in preview.text
    with Session(engine) as sess:
        assert not sess.exec(select(GradebookMark).where(GradebookMark.activity_id == activity)).all()
    assert client.post(location, data={"csrf": "bad"}).status_code == 403
    assert client.post(location, data={"csrf": token}, follow_redirects=False).status_code == 303
    assert client.post(location, data={"csrf": token}).status_code == 404
    with Session(engine) as sess:
        preview = sega_preview.periods(sess, sess.get(Course, course), [sess.get(Partial, period)],
                                       list(sess.exec(select(Activity).where(Activity.course_id == course))))[0]
        assert {student["matricula"]: student["grade"] for student in preview["students"]} == {
            "010420": 8.6, "010421": 6.4, "010422": 7.4,
        }


def test_assistant_routes_gradebook_request_to_one_local_proposal(gradebook):
    """The structured form lands on a chat card (task 23 step 3 turn B); the review page is a second door."""
    from musai.models import Professor
    from tests.test_content_assistant import wait

    client, professor, course, period, _ = gradebook
    base = f"/courses/{course}"
    with Session(engine) as sess:
        owner = sess.get(Professor, professor).email
    response = client.post(base + "/content-assistant/propose", follow_redirects=False, data={
        "csrf": routes_content._csrf(professor, course),
        "prompt": "Gradebook: activity: Lab journal; period: Partial 1; category: Default; weight: 20%; 010420=90",
    })
    assert response.status_code == 303, response.text
    job = wait(owner)
    result = job["result"]
    assert result["route"] == "gradebook" and not result["gradebook"]["saved"], result
    text = result["answer"]["text"]
    assert "New activity outside Moodle: **Lab journal**" in text and "weight 20%" in text
    assert "**Ada Filter** · Lab journal: — → 90" in text
    location = result["answer"]["review_url"]
    assert "/grades/review/" in location and "Lab journal" in client.get(location).text
    assert client.post(location, data={"csrf": activity_views.csrf(professor, course, "gradebook")},
                       follow_redirects=False).status_code == 303
    assert "Lab journal" in client.get(base + f"/grades?view=period-{period}").text
    card = client.get(base + f"/content-assistant/{job['id']}").text
    assert "data-gradebook-saved" in card and "data-gradebook-apply" not in card and "data-answer-review" not in card
