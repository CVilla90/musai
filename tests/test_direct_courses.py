"""Courses read straight from their Moodle space are full courses: Campus Virtual is only an index
(the owner, December 21, 2026)."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select

from musai.automation import sega
from musai.db import engine
from musai.mapping import _direct_tiles, apply_mapping, parse_tile, plan_mapping, sega_group_of
from musai.models import Course, Professor
from musai.semesters import ensure_current_semester

HOST = "virtual3.uach.mx"


def tiles(*names, host=HOST):
    return _direct_tiles([{"id": 100 + n, "fullname": full, "shortname": short}
                          for n, (full, short) in enumerate(names)], host)


@pytest.mark.parametrize("full,short,group,subject,level", [
    ("2ED-B - INGLES II - 544064", "2ED-B - INGLES II - 5500 - 02 - 544064", "2-LED-B", "INGLES II", 2),
    ("3MH-A - INGLES III - 542018", "", "3-LMH-A", "INGLES III", 3),
    ("INGLES I", "1MH-B - INGLES I - 5500 - 01 - 544081", "1-LMH-B", "INGLES I", 1),
    ("3EN-B - ANATOMIA HUMANA - 540001", "", "3-LEN-B", "ANATOMIA HUMANA", 3),
    ("1EF-A - TEORIA - PRACTICA - 548311", "", "1-LEF-A", "TEORIA - PRACTICA", 1),
])
def test_the_moodle_title_says_the_group_and_subject(full, short, group, subject, level):
    tile = tiles((full, short))[0]
    assert (tile.group_code, tile.subject, tile.level, tile.identified) == (group, subject, level, True)
    portal = parse_tile(f"{subject} Ciclo: X Grupo: {group[0]}{group[3:]}", idc="1")
    assert (portal.group_code, portal.subject) == (tile.group_code, tile.subject)  # what Campus Virtual would say


@pytest.mark.parametrize("name", ["Curso de prueba", "INGLES II - 544064", "2ED-B INGLES II", "2ED-B - INGLES II",
                                  "Copia de 2ED-B - INGLES II - 544064", "2ED-B - INGLES II - 02"])
def test_a_title_in_another_shape_is_never_guessed(name):
    tile = tiles((name, "SHORT"))[0]
    assert not tile.identified and tile.group_code == "SHORT"


@pytest.fixture
def db():
    made = create_engine("sqlite://")
    SQLModel.metadata.create_all(made)
    with Session(made) as sess:
        yield sess


def refresh(sess, found):
    plan = plan_mapping(found, list(sess.exec(select(Course))))
    apply_mapping(sess, plan, professor_id=1, semester_id=1)
    return plan


def test_a_direct_course_is_complete_and_stays_as_it_is(db):
    refresh(db, tiles(("2ED-B - INGLES II - 544064", "")))
    course = db.exec(select(Course)).one()
    assert not course.catalog_only and not course.needs_group and sega_group_of(course) == "2ED-B"
    assert refresh(db, tiles(("2ED-B - INGLES II - 544064", ""))).unchanged


def test_a_course_saved_before_this_is_completed_by_the_next_refresh(db):
    db.add(Course(semester_id=1, professor_id=1, subject="2ED-B - INGLES II - 544064", moodle_course_id="100", level=2,
                  group_code="2ED-B - INGLES II - 5500 - 02 - 544064", sega_group_label="2ED-B - INGLES II - 5500 - 02 - 544064",
                  moodle_server="virtual3", mapped_at=datetime.utcnow()))
    db.commit()
    course = db.exec(select(Course)).one()
    assert course.needs_group and not course.catalog_only and sega_group_of(course) == ""
    refresh(db, tiles(("2ED-B - INGLES II - 544064", "")))
    db.refresh(course)
    assert (course.group_code, course.subject, sega_group_of(course)) == ("2-LED-B", "INGLES II", "2ED-B")


def test_a_direct_refresh_never_replaces_campus_virtual_or_the_professor(db):
    refresh(db, tiles(("Taller", "TALLER-X")))
    course = db.exec(select(Course)).one()
    assert course.needs_group
    course.sega_group_label = course.group_code = "4XY-C"
    db.add(course)
    db.commit()
    refresh(db, tiles(("9ZZ-Z - OTRA - 999999", "")))
    db.refresh(course)
    assert course.group_code == "4XY-C" and not course.needs_group


def test_sega_never_opens_a_group_nobody_named():
    page = SimpleNamespace(evaluate=lambda *_: pytest.fail("SEGA's list was searched"))
    assert sega._open_group(page, "INGLES II", "") is False


def test_the_subject_for_sega_is_the_level_only_for_english():
    def subject(name, level):
        return sega.sega_subject(SimpleNamespace(subject=name, level=level))

    assert subject("INGLES II", 2) == subject("English II", 2) == "INGLES II"
    assert subject("ANATOMIA HUMANA", 3) == "ANATOMIA HUMANA"


@pytest.fixture
def unnamed(my_course):
    professor_id, _ = my_course
    with Session(engine) as sess:
        course = Course(semester_id=ensure_current_semester(sess).id, professor_id=professor_id, subject="Taller", level=0,
                        group_code="TALLER-X", moodle_course_id="778899", moodle_server="virtual3",
                        moodle_fullname="Taller", mapped_at=datetime.utcnow())
        sess.add(course)
        sess.commit()
        course_id = course.id
    yield course_id
    with Session(engine) as sess:
        sess.delete(sess.get(Course, course_id))
        sess.commit()


def test_every_tab_opens_and_only_sega_waits_for_the_group(sign_in, unnamed):
    from musai.assistant.course_sega import NO_GROUP, review
    from musai.models import Partial
    from musai.web.app import app

    client = sign_in(TestClient(app, follow_redirects=False))
    for tab in ("overview", "activities", "cronograma", "grades", "grader", "transfer", "mensajes", "weights"):
        assert client.get(f"/courses/{unnamed}/{tab}").status_code == 200, tab
    page = client.get(f"/courses/{unnamed}/overview").text
    assert "Everything works except SEGA" in page and f'action="/courses/{unnamed}/group"' in page

    def problems():
        with Session(engine) as sess:
            course = sess.get(Course, unnamed)
            return [text for text, _ in review(sess, sess.get(Professor, course.professor_id), course, Partial(
                id=-1, course_id=unnamed, name="Parcial 1", sega_evaluacion="PARCIAL 1"))["problems"]]

    assert NO_GROUP in problems()
    for bad in ({"group": "B", "subject": "INGLES II"}, {"group": "<b>", "subject": "INGLES II"}, {"group": "2ED-B", "subject": ""}):
        assert "group_error=1" in client.post(f"/courses/{unnamed}/group", data=bad).headers["location"]
    assert client.post(f"/courses/{unnamed}/group", data={"group": " 2ed-b ", "subject": "ingles ii"}).status_code == 303
    with Session(engine) as sess:
        course = sess.get(Course, unnamed)
        assert (course.group_code, sega_group_of(course), course.subject, course.level) == ("2-LED-B", "2ED-B", "INGLES II", 2)
    assert NO_GROUP not in problems()
    assert "Everything works except SEGA" not in client.get(f"/courses/{unnamed}/overview").text


def test_another_professors_course_cannot_be_renamed(sign_in):
    from musai.web.app import app

    with Session(engine) as sess:
        other = Professor(email="not.mine@uach.mx")
        sess.add(other)
        sess.flush()
        course = Course(semester_id=ensure_current_semester(sess).id, professor_id=other.id, subject="X", level=0,
                        group_code="X-1")
        sess.add(course)
        sess.commit()
        ids = course.id, other.id
    try:
        client = sign_in(TestClient(app, follow_redirects=False))
        assert client.post(f"/courses/{ids[0]}/group", data={"group": "2ED-B", "subject": "INGLES II"}).status_code == 404
    finally:
        with Session(engine) as sess:
            sess.delete(sess.get(Course, ids[0]))
            sess.commit()
            sess.delete(sess.get(Professor, ids[1]))
            sess.commit()


def test_saving_dates_signs_in_to_the_courses_own_space(unnamed, monkeypatch):
    """The Dates page's Apply once went through Campus Virtual, and failed whenever that was down."""
    from musai.web import routes_dates

    seen = {}
    monkeypatch.setattr("musai.automation.credentials.resolve_for_professor",
                        lambda *a, **k: SimpleNamespace(username="u", password="p", is_self=True))
    monkeypatch.setattr("musai.coursedates.apply.apply_plan", lambda **kw: seen.update(kw) or {"ok": True})
    for name in ("current.record_written", "late_windows.arm", "scheduled_grading.arm"):
        monkeypatch.setattr(f"musai.coursedates.{name}", lambda *a, **k: None)
    plan = SimpleNamespace(writable=[SimpleNamespace(cmid="1", name="Quiz 1", changes=[])])
    with Session(engine) as sess:
        professor_id = sess.get(Course, unnamed).professor_id
    assert routes_dates._apply_editor_steps(0, professor_id, unnamed, ("778899", HOST), plan, {}, {})["ok"]
    assert seen["direct_host"] == HOST and seen["idc"] == "778899"
