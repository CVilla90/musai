"""`course_choices`: the courses a course page may offer to switch to (asked by Codex for 22B)."""

from types import SimpleNamespace

import pytest
from sqlmodel import Session

from musai.db import engine
from musai.models import Course, Professor, Semester
from musai.semesters import ensure_current_semester, semester_label
from musai.web import navigation
from musai.web.app import templates


@pytest.fixture
def world():
    """Two professors, two periods, an ordinary course, a mapped-later course and Capacitación."""
    made = []
    try:
        with Session(engine, expire_on_commit=False) as sess:
            current = ensure_current_semester(sess)
            older = Semester(name="1999-1", starts_on=current.starts_on.replace(year=1999),
                             ends_on=current.ends_on.replace(year=1999))
            mine = Professor(email="choices-a@uach.mx", full_name="Colleague A", access="approved")
            other = Professor(email="choices-b@uach.mx", full_name="Colleague B", access="approved")
            sess.add_all([older, mine, other])
            sess.commit()
            made += [older, mine, other]

            def course(owner, semester, group, **extra):
                row = Course(professor_id=owner.id, semester_id=semester.id, subject="INGLES I",
                             level=1, group_code=group, **extra)
                sess.add(row)
                return row

            rows = {
                "b": course(mine, current, "CH-B", moodle_server="virtual3", moodle_fullname="Inglés I B"),
                "a": course(mine, current, "CH-A", moodle_server="aulas1", moodle_fullname="Inglés I A"),
                "staging": course(mine, current, "CH-CAP", moodle_env="staging", moodle_server="capacitacion"),
                "old": course(mine, older, "CH-OLD", moodle_server="virtual3"),
                "theirs": course(other, current, "CH-THEIRS", moodle_server="virtual3"),
            }
            sess.commit()
            for row in rows.values():
                sess.refresh(row)
            made[:0] = rows.values()
        yield SimpleNamespace(mine=mine, other=other, label=semester_label(current.name), **rows)
    finally:
        with Session(engine) as sess:
            for row in made:  # courses first, then the professors and the old period
                found = sess.get(type(row), row.id)
                if found is not None:
                    sess.delete(found)
                    sess.commit()


def _choices(world, course, *, capacitacion=False, monkeypatch):
    monkeypatch.setattr(navigation, "capacitacion_access", lambda professor, sess=None: capacitacion)
    with Session(engine) as sess:
        return navigation.choices_for(sess, sess.get(Professor, world.mine.id), course)


def test_same_period_own_courses_in_group_order_without_capacitacion(world, monkeypatch):
    choices = _choices(world, world.b, monkeypatch=monkeypatch)
    assert [c["group_code"] for c in choices] == ["CH-A", "CH-B"]
    first = choices[0]
    assert first == {"id": world.a.id, "subject": "INGLES I", "group_code": "CH-A",
                     "semester_label": world.label, "moodle_space": "aulas1.uach.mx",
                     "catalog_only": False, "url": f"/courses/{world.a.id}"}


def test_capacitacion_appears_only_with_access_and_is_catalog_only(world, monkeypatch):
    choices = _choices(world, world.a, capacitacion=True, monkeypatch=monkeypatch)
    staging = [c for c in choices if c["group_code"] == "CH-CAP"]
    assert staging and staging[0]["catalog_only"] is True
    assert staging[0]["moodle_space"] == "capacitacion.uach.mx"


def test_another_period_and_another_professor_never_appear(world, monkeypatch):
    groups = {c["group_code"] for c in _choices(world, world.a, capacitacion=True, monkeypatch=monkeypatch)}
    assert "CH-OLD" not in groups and "CH-THEIRS" not in groups
    assert [c["group_code"] for c in _choices(world, world.old, monkeypatch=monkeypatch)] == ["CH-OLD"]


def test_a_course_that_is_not_theirs_offers_nothing(world, monkeypatch):
    assert _choices(world, world.theirs, monkeypatch=monkeypatch) == []


def test_the_template_helper_reads_the_signed_in_professor_and_the_page_course(world, monkeypatch):
    monkeypatch.setattr(navigation, "capacitacion_access", lambda professor, sess=None: False)
    template = templates.env.from_string(
        "{% for c in course_choices() %}{{ c.group_code }};{% endfor %}")
    signed_in = SimpleNamespace(state=SimpleNamespace(lang="es"), session={"user": {"email": "Choices-A@uach.mx"}})
    assert template.render(request=signed_in, course=world.b) == "CH-A;CH-B;"
    other = SimpleNamespace(state=SimpleNamespace(lang="es"), session={"user": {"email": "choices-b@uach.mx"}})
    assert template.render(request=other, course=world.b) == ""
    signed_out = SimpleNamespace(state=SimpleNamespace(lang="es"), session={})
    assert template.render(request=signed_out, course=world.b) == ""
    assert template.render(request=signed_in) == ""
