"""A professor's browser gets a page with a way back; scripts, htmx and the app keep the plain answer."""
import pytest
from fastapi.testclient import TestClient

from musai import i18n
from musai.semesters import semester_label
from musai.web.app import app

PAGE = {"accept": "text/html,application/xhtml+xml"}


def test_a_refusal_is_a_page_in_the_professors_language(sign_in, my_course, monkeypatch):
    from musai.web import language

    monkeypatch.setattr(language, "current", lambda request: "es")
    client = sign_in(TestClient(app, base_url="http://testserver"))
    page = client.get("/courses/999999/history", headers={**PAGE, "referer": "http://testserver/courses/1/history?kind=sega"})
    assert page.status_code == 404 and page.headers["content-type"].startswith("text/html")
    assert "Ese curso no existe." in page.text and '{"detail"' not in page.text and 'href="/courses/1/history?kind=sega"' in page.text
    other = client.get("/courses/999999/history", headers={**PAGE, "referer": "https://other.example/x"})
    assert "other.example" not in other.text
    twisted = client.get("/courses/999999/history", headers={**PAGE, "referer": "http://testserver//other.example/x"})
    assert 'href="//' not in twisted.text
    missing = client.get("/no-such-address", headers=PAGE)
    assert missing.status_code == 404 and "problem-title" in missing.text


def test_admin_and_a_bad_address_are_pages_too(sign_in, my_course, monkeypatch):
    from musai.web import routes_admin

    monkeypatch.setattr(routes_admin, "is_panel_owner", lambda request: False)
    client = sign_in(TestClient(app))
    for path, status in (("/admin", 404), ("/courses/abc/history", 422)):
        page = client.get(path, headers=PAGE)
        assert page.status_code == status and "problem-title" in page.text and "detail" not in page.text[:200]


def test_everyone_else_gets_the_plain_answer(sign_in, my_course):
    client = sign_in(TestClient(app))
    for headers in ({}, {"accept": "application/json"}, {**PAGE, "hx-request": "true"}):
        answer = client.get("/courses/999999/history", headers=headers)
        assert answer.status_code == 404 and answer.json()["detail"]


def test_signed_out_the_page_still_opens():
    page = TestClient(app).get("/no-such-address", headers=PAGE, follow_redirects=False)
    assert page.status_code in (303, 404) and (page.status_code == 303 or "problem-title" in page.text)


def test_an_error_inside_a_page_is_a_page_with_its_reference(sign_in, my_course, monkeypatch):
    from musai.web import routes_work

    client = sign_in(TestClient(app, raise_server_exceptions=False))
    monkeypatch.setattr(routes_work, "owned_course", lambda *a, **k: 1 / 0)
    page = client.get(f"/courses/{my_course[1]}/scheduled", headers=PAGE)
    assert page.status_code == 500 and "problem-title" in page.text and "ZeroDivision" not in page.text
    assert client.get(f"/courses/{my_course[1]}/scheduled").text == "Internal Server Error"


def test_a_request_from_a_second_window_is_told_not_lost(sign_in, my_course, monkeypatch):
    from musai.web import routes_content

    client, course = sign_in(TestClient(app, follow_redirects=False)), my_course[1]
    monkeypatch.setattr(routes_content.jobs, "running_for", lambda *a, **k: {"id": 7, "params": {"prompt": "first"}})
    monkeypatch.setattr(routes_content, "_scope", lambda *a: (type("P", (), {"email": "professor@uach.mx", "id": 1})(), None))
    monkeypatch.setattr(routes_content, "authoring_enabled", lambda *a: False)
    sent = {text: client.post(f"/courses/{course}/content-assistant/propose", data={"prompt": text, "csrf": "x"}).headers["location"]
            for text in ("first", "second")}
    assert "busy=1" in sent["second"] and "busy" not in sent["first"]


@pytest.mark.parametrize("lang, label", [("es", "Ago–Dic 2026"), ("en", "Aug–Dec 2026")])
def test_terms_speak_the_pages_language(lang, label):
    assert semester_label("2026-2", lang) == label


def test_one_is_singular_and_the_rest_is_not():
    say = lambda n, lang: i18n.translate("{n} activities", lang, n=n)
    assert [say(1, "en"), say(2, "en"), say(1, "es"), say(11, "es"), say("1", "es")] == [
        "1 activity", "2 activities", "1 actividad", "11 actividades", "1 actividad"]
