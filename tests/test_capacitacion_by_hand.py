"""Capacitación is a space any professor may add by hand; it is never offered by default.

Owner decision, December 14, 2026. The Course Assistant's authoring pilot and the recovery
simulation in Capacitación stay limited to the owner's local development workspace.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.config import settings
from musai.db import engine
from musai.models import Course, Professor, ProfessorMoodleSources
from musai.moodle_spaces import (CAPACITACION, capacitacion_access, development_access,
                                 source_preferences)
from musai.semesters import ensure_current_semester

EMAIL = "capacitacion.tester@uach.mx"


@pytest.fixture
def cloud(monkeypatch):
    """The published app: an APP_BASE_URL, so no local development workspace for anyone."""
    monkeypatch.setattr(settings, "app_base_url", "https://musai-uach.example")


@pytest.fixture
def professor():
    with Session(engine, expire_on_commit=False) as sess:
        prof = sess.exec(select(Professor).where(Professor.email == EMAIL)).first()
        if prof is None:
            prof = Professor(email=EMAIL, full_name="Colleague A", access="approved")
            sess.add(prof)
            sess.commit()
            sess.refresh(prof)
        saved = sess.get(ProfessorMoodleSources, prof.id)
        if saved is not None:
            sess.delete(saved)
            sess.commit()
        return prof


@pytest.fixture
def client(sign_in, cloud, professor):
    from musai.web.app import app

    return sign_in(TestClient(app, follow_redirects=False), email=EMAIL, name="Colleague A")


def _staging_course(prof: Professor) -> int:
    with Session(engine) as sess:
        course = sess.exec(select(Course).where(Course.professor_id == prof.id,
                                                Course.moodle_env == "staging")).first()
        if course is None:
            course = Course(semester_id=ensure_current_semester(sess).id, professor_id=prof.id,
                            subject="INGLES I", level=1, group_code="1-LED-A",
                            moodle_course_id="162", moodle_env="staging",
                            moodle_server="capacitacion")
            sess.add(course)
            sess.commit()
            sess.refresh(course)
        return course.id


def test_it_is_not_offered_by_default(cloud, professor):
    with Session(engine) as sess:
        enabled, available = source_preferences(sess, professor)
    assert CAPACITACION not in enabled and CAPACITACION not in available
    assert not capacitacion_access(professor)


def test_any_professor_may_add_it_by_hand_and_then_use_its_courses(client, professor):
    course_id = _staging_course(professor)
    assert client.get(f"/courses/{course_id}/overview").status_code == 404

    r = client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["virtual3.uach.mx"], "add_host": "capacitacion.uach.mx",
        "intent": "save"})
    assert r.status_code == 303, r.text[:300]

    assert capacitacion_access(professor)
    with Session(engine) as sess:
        enabled, available = source_preferences(sess, professor)
    assert CAPACITACION in enabled and CAPACITACION in available
    assert client.get(f"/courses/{course_id}/overview").status_code == 200

    # Unticking it takes the space, and its courses, away again.
    r = client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["virtual3.uach.mx"], "intent": "save"})
    assert r.status_code == 303
    assert not capacitacion_access(professor)
    assert client.get(f"/courses/{course_id}/overview").status_code == 404


def test_the_authoring_pilot_stays_the_owners_local_workspace(client, professor):
    from musai.web.routes_content import authoring_enabled
    from musai.web.routes_recovery import simulation_available

    client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["virtual3.uach.mx"], "add_host": "capacitacion.uach.mx",
        "intent": "save"})
    with Session(engine) as sess:
        course = sess.get(Course, _staging_course(professor))
    assert capacitacion_access(professor)
    assert not development_access(professor)
    assert not authoring_enabled(professor, course)
    assert not simulation_available(professor, course)
