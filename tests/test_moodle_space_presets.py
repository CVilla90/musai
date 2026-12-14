"""Settings → Moodle spaces: the presets, the portal note, and the reset (owner decision,
December 14, 2026). aulas1 and virtual3 are the presets; professors add their own spaces; the
Campus Virtual portal is listed but never ticked by default while it is down."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.config import settings
from musai.db import engine
from musai.models import Course, Professor, ProfessorMoodleSources
from musai.moodle_spaces import PORTAL, capacitacion_access, source_preferences
from musai.semesters import ensure_current_semester

EMAIL = "presets.tester@uach.mx"


@pytest.fixture
def professor(monkeypatch):
    monkeypatch.setattr(settings, "app_base_url", "https://musai-uach.example")
    with Session(engine, expire_on_commit=False) as sess:
        prof = sess.exec(select(Professor).where(Professor.email == EMAIL)).first()
        if prof is None:
            prof = Professor(email=EMAIL, full_name="Colleague B", access="approved")
            sess.add(prof)
            sess.commit()
            sess.refresh(prof)
        saved = sess.get(ProfessorMoodleSources, prof.id)
        if saved is not None:
            sess.delete(saved)
            sess.commit()
        return prof


@pytest.fixture
def client(sign_in, professor):
    from musai.web.app import app

    return sign_in(TestClient(app, follow_redirects=False), email=EMAIL, name="Colleague B")


def _enabled(prof):
    with Session(engine) as sess:
        return source_preferences(sess, prof)


def test_the_presets_are_aulas1_and_virtual3_even_with_courses_elsewhere(professor):
    with Session(engine) as sess:
        if not sess.exec(select(Course).where(Course.professor_id == professor.id)).first():
            sess.add(Course(semester_id=ensure_current_semester(sess).id, professor_id=professor.id,
                            subject="INGLES II", level=2, group_code="2-LED-Z", moodle_course_id="777",
                            moodle_server="aulas2.uach.mx"))
            sess.commit()
    enabled, available = _enabled(professor)
    assert enabled == ["aulas1.uach.mx", "virtual3.uach.mx"]
    assert available == [PORTAL, "aulas1.uach.mx", "virtual3.uach.mx"]


def test_the_page_lists_the_portal_unticked_with_a_note(client):
    page = client.get("/settings?tab=moodle").text
    assert "Add and save" in page and "Reset Moodle spaces" in page
    assert "Currently down. Choose individual spaces below." in page
    portal_radio = page.split('id="moodle-from-portal"')[1].split(">")[0]
    assert "checked" not in portal_radio


def test_reset_forgets_added_spaces_and_keeps_the_rest(client, professor):
    r = client.post("/settings/moodle", data={
        "mode": "direct", "sources": ["aulas1.uach.mx"], "add_host": "capacitacion", "intent": "save"})
    assert r.status_code == 303
    assert capacitacion_access(professor)
    assert _enabled(professor)[0] == ["aulas1.uach.mx", "capacitacion.uach.mx"]

    r = client.post("/settings/moodle/reset")
    assert r.status_code == 303 and "tab=moodle" in r.headers["location"]
    with Session(engine) as sess:
        assert sess.get(ProfessorMoodleSources, professor.id) is None
        assert sess.get(Professor, professor.id) is not None
    assert not capacitacion_access(professor)
    assert _enabled(professor) == (["aulas1.uach.mx", "virtual3.uach.mx"],
                                   [PORTAL, "aulas1.uach.mx", "virtual3.uach.mx"])
    # Resetting twice is harmless.
    assert client.post("/settings/moodle/reset").status_code == 303
