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
    """Authoring itself is open to colleagues since December 14 (tests below); the pilot extras
    and the recovery simulation are not."""
    from musai.web.routes_content import owner_pilot
    from musai.web.routes_recovery import simulation_available

    client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["virtual3.uach.mx"], "add_host": "capacitacion.uach.mx",
        "intent": "save"})
    with Session(engine) as sess:
        course = sess.get(Course, _staging_course(professor))
    assert capacitacion_access(professor)
    assert not development_access(professor)
    assert not owner_pilot(professor, course)
    assert not simulation_available(professor, course)


# ── Course Assistant in Capacitación, and the hosts a professor may add (December 14, 2026) ──

from types import SimpleNamespace

from musai.coursebuild import content_moodle
from musai.coursebuild.content_agent import PILOT_COURSE, PILOT_SECTION
from musai.moodle_spaces import source_host
from musai.web import routes_content


@pytest.mark.parametrize(("value", "host"), [
    ("aulas1.uach.mx", "aulas1.uach.mx"), ("aulas7", "aulas7.uach.mx"),
    ("https://virtual12.uach.mx/", "virtual12.uach.mx"), ("Virtual3.UACH.mx", "virtual3.uach.mx"),
    ("capacitacion", "capacitacion.uach.mx"), ("capacitacion.uach.mx", "capacitacion.uach.mx"),
    ("capacitacion2", "capacitacion2.uach.mx"), ("capacitacion15.uach.mx", "capacitacion15.uach.mx"),
    ("campusvirtual.uach.mx", "campusvirtual.uach.mx"),
    ("aulas", ""), ("aulas0.uach.mx", ""), ("capacitacion0", ""), ("aulas100.uach.mx", ""),
    ("capacitacionx.uach.mx", ""), ("moodle.uach.mx", ""), ("aulas1.uach.mx.example.com", ""),
    ("aulas1.uach.com", ""), ("aulas1.example.mx", ""), ("", ""), (None, ""),
])
def test_only_aulas_virtual_and_capacitacion_hosts_on_uach_are_accepted(value, host):
    assert source_host(value) == host


def test_a_numbered_capacitacion_is_an_ordinary_space_added_by_hand(client, professor):
    r = client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["virtual3.uach.mx"], "add_host": "capacitacion2", "intent": "save"})
    assert r.status_code == 303, r.text[:300]
    with Session(engine) as sess:
        enabled, available = source_preferences(sess, professor)
    assert "capacitacion2.uach.mx" in enabled and "capacitacion2.uach.mx" in available
    assert not capacitacion_access(professor)   # not the Capacitación space itself

    r = client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["virtual3.uach.mx"], "add_host": "moodle.example.com", "intent": "save"})
    assert r.status_code == 200 and "supported UACH Moodle space" in r.text


def test_a_colleague_who_added_it_may_author_hidden_content_without_the_pilot(client, professor, monkeypatch):
    course_id = _staging_course(professor)
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
    assert not routes_content.authoring_enabled(professor, course)

    client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["virtual3.uach.mx"], "add_host": "capacitacion", "intent": "save"})
    assert routes_content.authoring_enabled(professor, course)
    assert routes_content.enabled(professor, course)
    assert not routes_content.owner_pilot(professor, course)
    with Session(engine) as sess:
        assert routes_content.context(sess, professor, course)["content_always_hidden"]
    assert client.get(f"/courses/{course_id}/workspace/content").status_code == 200

    # Asking for visible content still starts it hidden, as in a production course.
    started = {}
    monkeypatch.setattr(routes_content.jobs, "running_for", lambda *_, **__: None)
    monkeypatch.setattr(routes_content.jobs, "start",
                        lambda kind, owner, params, work: started.update(params) or 1)
    r = client.post(f"/courses/{course_id}/content-assistant/propose", data={
        "csrf": routes_content._csrf(professor.id, course_id), "prompt": "Create a new tab called abc",
        "hidden": False})
    assert r.status_code in (200, 303), r.text[:300]
    assert started["hidden"] is True

    # Not their course, or not yet approved: no authoring.
    other = Professor(id=professor.id + 10_000, email="someone.else@uach.mx", access="approved")
    assert not routes_content.authoring_enabled(other, course)
    monkeypatch.setattr(settings, "access_review", True)
    assert routes_content.authoring_enabled(professor, course)
    pending = Professor(**{**professor.model_dump(), "access": "pending"})
    assert not routes_content.authoring_enabled(pending, course)


def _moodle(pilot_allowed):
    site = content_moodle.ContentMoodle(SimpleNamespace(), f"https://{CAPACITACION}", int(PILOT_COURSE), "key")
    site.authoring = True
    site.pilot_allowed = pilot_allowed
    site.course_form = lambda: {"controls": {"format": ["onetopic"]}, "data": {"format": "onetopic"}}
    site.state = lambda: {"cm": [], "section": [
        {"id": PILOT_SECTION, "number": 1, "title": "Pilot", "visible": True, "cmlist": []}]}
    return site


def test_the_course_162_pilot_extras_need_the_owners_flag():
    snapshot = _moodle(False).snapshot()
    # Quiz and tab edits work in any tab with editing on (December 21, 2026); only the demo extras need the flag.
    assert snapshot["introduction_authoring"] and not snapshot["pilot_course"] and not snapshot["pilot"]

    snapshot = _moodle(True).snapshot()
    assert snapshot["pilot_course"] and snapshot["pilot"]
