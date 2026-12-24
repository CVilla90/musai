"""UACH passes undergraduate courses with 7 and graduate ones with 8 (the owner, December 23, 2026)."""

import re
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.assistant import course_history, course_passing, tools
from musai.config import settings
from musai.db import engine
from musai.grading import gradebook_sheet, passing
from musai.models import Course, CourseProgram, Enrollment, Partial, PartialGrade, Student
from musai.professors import get_or_create
from musai.reporting import export
from musai.semesters import ensure_current_semester
from musai.web.app import app
from musai.web.format import grade_colors
from tests.test_content_assistant import pilot, wait  # noqa: F401  (fixture)

GRADES = (6.9, 7.0, 7.9, 8.0, 9.5)


@pytest.fixture
def group():
    """`make(name)`: a course with that Moodle name and one graded partial with `GRADES`; `(professor, course, partial)`."""
    def make(name="2ED-B - INGLES II - 544064"):
        uid = uuid4().hex[:8]
        with Session(engine, expire_on_commit=False) as sess:
            professor = get_or_create(sess, email=f"pass.{uid}@uach.mx", full_name="Passing Professor")
            course = Course(professor_id=professor.id, semester_id=ensure_current_semester(sess).id, group_code=f"G-{uid}",
                            subject="INGLES II", level=2, moodle_course_id=uid, moodle_server="virtual3", moodle_fullname=name)
            sess.add(course)
            sess.flush()
            partial = Partial(course_id=course.id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
            students = [Student(matricula=f"{uid}{n}", full_name=f"Student {n}") for n in range(len(GRADES))]
            sess.add_all([partial, *students])
            sess.flush()
            for student, grade in zip(students, GRADES):
                sess.add(Enrollment(student_id=student.id, course_id=course.id))
                sess.add(PartialGrade(student_id=student.id, partial_id=partial.id, value_0_10=grade, sega_value=grade))
            sess.commit()
            return professor, course, partial
    return make


@pytest.mark.parametrize("name, mark", [
    ("2ED-B - INGLES II - 544064", 7), ("Inglés de especialidad", 7), ("Maestría en Educación - Seminario", 8),
    ("DOCTORADO EN FILOSOFIA", 8), ("Posgrado: Metodología", 8), ("MAESTRIA EN DERECHO", 8), ("El maestro y su aula", 7), (None, 7),
])
def test_the_courses_name_says_what_it_is_passed_with(name, mark):
    with Session(engine) as sess:
        assert passing.mark(sess, Course(id=-1, semester_id=1, subject="Seminario", level=1, group_code="X", moodle_fullname=name)) == mark


def test_the_professors_choice_wins_and_shows_on_overview(group, sign_in):
    professor, course, _ = group()
    client = sign_in(TestClient(app, follow_redirects=False), email=professor.email)
    page = f"/courses/{course.id}/overview"
    assert re.search(r"(Passing grade|Calificación mínima aprobatoria) · 7\b", client.get(page).text)
    for program, mark in (("graduate", 8), ("undergraduate", 7)):
        assert client.post(f"/courses/{course.id}/program", data={"program": program}).headers["location"] == page
        text = client.get(page).text
        assert re.search(rf"(Passing grade|Calificación mínima aprobatoria) · {mark}\b", text)
        assert f'<option value="{program}" selected>' in text
    assert client.post(f"/courses/{course.id}/program", data={"program": "other"}).status_code == 422
    named = group("MAESTRIA EN DERECHO")[1]
    with Session(engine) as sess:  # a wrong guess can be corrected too
        passing.choose(sess, named.id, False)
        assert passing.mark(sess, named) == 7


def test_only_its_professor_can_say_it(group, sign_in):
    _, course, _ = group()
    stranger = group()[0]
    client = sign_in(TestClient(app, follow_redirects=False), email=stranger.email)
    assert client.post(f"/courses/{course.id}/program", data={"program": "graduate"}).status_code == 404
    with Session(engine) as sess:
        assert sess.get(CourseProgram, course.id) is None


@pytest.mark.parametrize("name, mark, passed", [("2ED-B - INGLES II - 544064", 7.0, 4), ("Maestría en Educación", 8.0, 2)])
def test_every_count_uses_the_courses_mark(group, sign_in, name, mark, passed):
    professor, course, partial = group(name)
    status = tools._group_status(professor.id, course.group_code)
    assert (status["passing grade"], status["partials"][0]["passing"]) == (mark, passed)
    assert tools._partial_trend(professor.id, course.group_code)["trend"][0]["pass_rate_pct"] == 20.0 * passed
    risk = tools._at_risk(professor.id, course.group_code)
    assert (risk["listed below"], risk["at_risk_count"]) == (mark, len(GRADES) - passed)
    assert tools._at_risk(professor.id, course.group_code, threshold=9)["at_risk_count"] == 4  # a mark they asked for

    sheet = {"view": "summary", "groups": [{"columns": [{"key": "p1", "total": True}]}],
             "rows": [{"student": Student(matricula=str(n), full_name=str(n)), "scores": {"p1": grade}, "estimates": set()}
                      for n, grade in enumerate(GRADES)]}
    for state, count in (("passing", passed), ("below", len(GRADES) - passed)):
        assert len(gradebook_sheet.filter_sheet(sheet, course.id, {"grade": "p1", "status": state}, mark)["filtered_rows"]) == count

    client = sign_in(TestClient(app), email=professor.email)
    assert f"(≥ {mark})" in client.get(f"/courses/{course.id}/partial/{partial.id}").text
    cells = [str(cell.value) for row in export.build_group_workbook(course.id).active.iter_rows() for cell in row if cell.value]
    assert any(f"Aprobatoria {mark}." in cell for cell in cells)


def test_colors_turn_at_the_mark():
    hue = lambda grade, mark: int(re.match(r"hsl\((\d+)", grade_colors(grade, mark)["text"])[1])
    assert hue(7.5, 7.0) > 52 and hue(7.5, 8.0) < 38  # yellow-green, orange
    assert hue(8, 8.0) == 52 and hue(10, 8.0) == hue(10, 7.0) == 128


def test_no_other_code_decides_what_passes():
    fixed = re.compile(r"(?:(?:grade|value|final|_10|\bg|\bv)\W{0,3}\s*(?:<|>=)\s*7(?:\.0)?(?![\d.])|PASS_MARK\s*=|passing (?:is )?7|≥ 7)")
    root = Path(passing.__file__).parents[1]
    bands = "elif v < 7:"  # the assistant's 6-7, 7-8, 8-9 distribution, not a pass line
    found = [f"{path.name}: {line.strip()[:100]}" for path in (*root.rglob("*.py"), *root.rglob("*.html")) if path.name != "passing.py"
             for line in path.read_text(encoding="utf-8").splitlines() if fixed.search(line) and bands not in line]
    assert found == []
    assert all(fixed.search(line) for line in (  # each of these was in the code
        'if r["final_10"] >= 7.0', "(value >= 7 if", "else value < 7)", "PASS_MARK = 7.0", "passing is 7.0", "(passing 7.0)", "(≥ 7.0)"))


def test_a_new_terms_course_keeps_what_its_professor_said_about_the_subject(group):
    from musai.mapping import MappingPlan, Tile, apply_mapping

    professor, first, _ = group()
    _, second, _ = group()  # the same subject, another professor
    marks = []

    def new_term(owner, subject):
        idc = uuid4().hex[:8]
        with Session(engine, expire_on_commit=False) as sess:
            tile = Tile(idc=idc, subject=subject, group_code=f"N-{idc}", level=2, cycle=None, server="virtual3", raw=subject)
            apply_mapping(sess, MappingPlan(new=[tile]), professor_id=owner, semester_id=ensure_current_semester(sess).id)
            course = sess.exec(select(Course).where(Course.moodle_course_id == idc)).one()
            return course, passing.mark(sess, course)

    with Session(engine) as sess:
        passing.choose(sess, first.id, True)
        sess.commit()
    taught, mark = new_term(professor.id, "Inglés II")  # Moodle wrote it with an accent this time
    marks += [mark, new_term(professor.id, "INGLES III")[1], new_term(second.professor_id, "INGLES II")[1]]
    assert marks == [8, 7, 7]  # only that subject, and only that professor
    with Session(engine) as sess:
        passing.choose(sess, taught.id, False)
        sess.commit()
    assert new_term(professor.id, "INGLES II")[1] == 7  # one says graduate and the other not: the name decides


@pytest.mark.parametrize("prompt", [
    "Este curso es de maestría, se aprueba con 8", "cambia la calificación mínima aprobatoria a 8", "pon este curso como maestría",
    "Set the passing grade to 8", "make this course graduate", "cambia este grupo a posgrado", "marca el curso como licenciatura",
])
def test_the_chat_never_builds_content_from_a_passing_grade_request(prompt):
    from musai.assistant import course_reader

    assert course_reader.needs_router(prompt)


@pytest.mark.parametrize("prompt, graduate", [
    ("Este curso es de maestría, se aprueba con 8", True), ("cambia la calificación mínima aprobatoria a 8", True),
    ("Set the passing grade to 8", True), ("make this course graduate", True), ("this is a master's course", True),
    ("marca el curso como licenciatura", False), ("change it to undergraduate", False), ("se aprueba con 7.0", False),
    ("change the passing grade from 7 to 8", True), ("cambia la mínima de 8 a 7", False), ("con 8, no con 7", True),
    ("this isn't a graduate course", False), ("no es de maestría, es licenciatura", False), ("no es licenciatura", True),
    ("en el 2ED-B se aprueba con 80", True), ("8", True), ("7 en vez de 8", False),
    ("cambia la calificación aprobatoria", None), ("this master's course is passed with 7", None), ("7 u 8", None),
])
def test_the_request_is_read_without_another_ai_call(prompt, graduate):
    assert course_passing.read(prompt) == (graduate, "")


def test_no_other_number_can_be_set():
    assert course_passing.read("set the passing grade to 6") == (None, "6")
    assert course_passing.read("se aprueba con 9.5")[1] == "9.5"


@pytest.fixture
def chat(pilot, monkeypatch):  # noqa: F811
    from musai.ai.gemini import AiResult
    from musai.assistant import course_reader
    from musai.web import routes_content

    client, engine, (professor_id, course_id, _), _, _ = pilot
    monkeypatch.setattr(course_passing, "engine", engine)
    monkeypatch.setattr(course_reader, "route", lambda prompt, **_: ("passing", AiResult(ok=True, calls=1)))
    csrf, base = routes_content._csrf(professor_id, course_id), f"/courses/{course_id}/content-assistant"

    def ask(prompt):
        client.post(base + "/propose", data={"csrf": csrf, "hidden": True, "prompt": prompt})
        return wait(settings.owner_email)

    def approve(job, **data):
        return client.post(f"{base}/{job['id']}/passing/apply", data={"csrf": csrf, **data}, headers={"HX-Request": "true"})

    return ask, approve, client, engine, course_id


def test_the_chat_changes_the_passing_grade_once_it_is_approved(chat):
    ask, approve, client, engine, course_id = chat
    job = ask("Este curso es de maestría")
    page = client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert "Passing grade: 7 → 8" in job["result"]["answer"]["text"] and "data-passing-apply" in page
    with Session(engine) as sess:
        assert passing.mark(sess, sess.get(Course, course_id)) == 7  # nothing until Approve
    assert "This course is passed with 8." in approve(job).text and "data-passing-refused" in approve(job).text
    assert "data-passing-saved" in client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
        assert passing.mark(sess, course) == 8
        said = [event for event in course_history.events(sess, course, 7) if event.say == "passing"]
        assert len(said) == 1 and said[0].values == {"before": "7", "grade": "8"}
    assert "already uses 8" in ask("se aprueba con 8")["result"]["answer"]["text"]


def test_a_card_from_before_another_change_is_refused(chat):
    ask, approve, client, engine, course_id = chat
    job = ask("Set the passing grade to 8")
    with Session(engine) as sess:
        passing.choose(sess, course_id, True)
        sess.commit()
    assert "changed since this proposal" in approve(job).text
    assert "Which one is this course?" in ask("change the passing grade")["result"]["answer"]["text"]


def test_the_chat_says_where_the_passing_grade_is_changed(group, monkeypatch):
    """Found December 23, 2026: "este curso es de maestría" was answered as if MUS+AI had changed it."""
    from musai.ai import gemini
    from musai.ai.gemini import AiResult
    from musai.assistant import course_reader

    professor, course, _ = group()
    seen = {}
    monkeypatch.setattr(gemini, "generate", lambda **asked: seen.update(asked) or AiResult(ok=True, text="7"))
    assert course_reader.answer(professor=professor, course=course, prompt="Es de maestría", lang="es", conversation=[],
                                files=[], load_contents=lambda: ({}, 0))["ok"]
    assert f"/courses/{course.id}/overview" in seen["system"] and "never repeat what the professor said" in seen["system"]
