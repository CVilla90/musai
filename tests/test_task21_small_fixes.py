"""Task 21: catalog-only grades page, the public interface files, and University in the name."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.db import engine
from musai.models import Course, Professor
from musai.semesters import ensure_current_semester
from musai.web import auth, pwa


# ── A catalog-only course's grades page goes where its Grades tab goes ─────────
@pytest.fixture
def catalog_course(my_course, monkeypatch):
    """A course in the Capacitación space, for a professor who added it by hand (it isn't the owner's
    test workspace, where the Gradebook opens)."""
    monkeypatch.setattr("musai.config.settings.moodle_development_space_enabled", False)
    monkeypatch.setattr("musai.web.deps.capacitacion_access", lambda *_: True)
    professor_id, _ = my_course
    with Session(engine, expire_on_commit=False) as sess:
        course = Course(semester_id=ensure_current_semester(sess).id, professor_id=professor_id,
                        subject="INGLES II", level=2, group_code="2-TASK21", moodle_env="staging",
                        moodle_server="capacitacion", moodle_course_id="777",
                        mapped_at=datetime.utcnow(), moodle_fullname=None)
        sess.add(course)
        sess.commit()
        sess.refresh(course)
    assert course.catalog_only
    yield course.id
    with Session(engine) as sess:
        sess.delete(sess.get(Course, course.id))
        sess.commit()


@pytest.mark.parametrize("query", ["", "?view=tools", "?view=detailed"])
def test_a_catalog_only_grades_page_redirects_to_its_grading_workspace(sign_in, catalog_course, query):
    from musai.web.app import app

    client = sign_in(TestClient(app, follow_redirects=False))
    response = client.get(f"/courses/{catalog_course}/grades{query}")
    assert response.status_code == 303
    assert response.headers["location"] == f"/courses/{catalog_course}/workspace/grading"


def test_an_ordinary_course_still_gets_its_gradebook(sign_in, my_course):
    from musai.web.app import app

    _, course_id = my_course
    client = sign_in(TestClient(app, follow_redirects=False))
    assert client.get(f"/courses/{course_id}/grades").status_code == 200


# ── /assets/ui/: public, typed, versioned, and nothing else ────────────────────
@pytest.fixture
def ui_folder(tmp_path, monkeypatch):
    folder = tmp_path / "ui"
    (folder / "fonts").mkdir(parents=True)
    (folder / "app.css").write_text("body{color:#111}", encoding="utf-8")
    (folder / "fonts" / "inter.woff2").write_bytes(b"wOF2fake")
    (folder / "mark.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    (folder / "notes.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (folder / ".secret.css").write_text("hidden", encoding="utf-8")
    (tmp_path / "outside.css").write_text("outside", encoding="utf-8")
    monkeypatch.setattr(pwa, "UI_ASSETS", folder)
    return folder


def test_interface_files_are_public_typed_and_cached_by_version(ui_folder):
    from musai.web.app import app

    client = TestClient(app, follow_redirects=False)  # not signed in
    url = pwa.ui_asset("app.css")
    assert url.startswith("/assets/ui/app.css?v=") and len(url.split("v=")[1]) == 12

    fresh = client.get(url)
    assert fresh.status_code == 200 and fresh.text == "body{color:#111}"
    assert fresh.headers["content-type"].startswith("text/css")
    assert fresh.headers["x-content-type-options"] == "nosniff"
    assert "immutable" in fresh.headers["cache-control"]

    unversioned = client.get("/assets/ui/app.css")
    assert unversioned.status_code == 200 and unversioned.headers["cache-control"] == "no-cache"
    stale = client.get("/assets/ui/app.css?v=000000000000")
    assert stale.headers["cache-control"] == "no-cache"

    font = client.get(pwa.ui_asset("fonts/inter.woff2"))
    assert font.status_code == 200 and font.headers["content-type"] == "font/woff2"

    svg = client.get("/assets/ui/mark.svg")
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert "sandbox" in svg.headers["content-security-policy"]


def test_a_new_build_gets_a_new_version(ui_folder):
    before = pwa.ui_asset("app.css")
    (ui_folder / "app.css").write_text("body{color:#222;margin:0}", encoding="utf-8")
    assert pwa.ui_asset("app.css") != before


@pytest.mark.parametrize("path", [
    "notes.html", ".secret.css", "%2e%2e/outside.css", "fonts/%2e%2e/%2e%2e/outside.css",
    "fonts", "missing.css", "..%5Coutside.css", "app.css/",
])
def test_only_served_types_inside_the_folder(ui_folder, path):
    from musai.web.app import app

    client = TestClient(app, follow_redirects=False)
    assert client.get(f"/assets/ui/{path}").status_code == 404


def test_a_template_linking_a_missing_file_fails_loudly(ui_folder):
    with pytest.raises(FileNotFoundError):
        pwa.ui_asset("missing.css")


def test_only_the_interface_folder_is_public():
    assert auth.is_public_path("/assets/ui/app.css")
    assert not auth.is_public_path("/assets/founder-portrait.jpg")
    assert not auth.is_public_path("/assets/")


# ── University, not UACH, in the name ──────────────────────────────────────────
def test_the_landing_subtitle_says_university_in_both_languages():
    from musai.web.app import app

    client = TestClient(app, follow_redirects=False)
    english = client.get("/lang/en", follow_redirects=True).text
    assert "Moodle · University · System + AI" in english
    assert "Moodle · UACH · Suite" not in english
    spanish = client.get("/lang/es", follow_redirects=True).text
    assert "Moodle · Universidad · Sistema + AI" in spanish
    assert app.description == "Moodle University System + AI — Professor Cockpit"
