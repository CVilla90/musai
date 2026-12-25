"""A professor's first visit: one card, the Moodle password, and the courses appear, each in its own term."""
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai import i18n, mapping, professors, semesters
from musai.automation.moodle_direct import MoodleSourceError, MoodleUnavailable, SignInRefused, trouble
from musai.db import engine
from musai.mapping import Tile
from musai.models import Course, Professor, Semester

CURRENT = semesters.semester_window()[0]
NEXT = (lambda year, term: f"{year}-2" if term == "1" else f"{int(year) + 1}-1")(*CURRENT.split("-"))


def _day(term: str, late: int = 0) -> date:
    year, number = term.split("-")
    return date(int(year), 1 if number == "1" else 8, 12 + late)


def tile(idc, starts=None, ends=None, host="aulas1"):
    return Tile(idc, f"Subject {idc}", f"{idc}-LED-A", server=host, direct=True, raw=f"Subject {idc}", starts_on=starts, ends_on=ends)


@pytest.fixture
def newcomer(sign_in, monkeypatch):
    """A signed-in professor with nothing yet, jobs that run at once, and a Moodle the test fills in."""
    from musai import jobs
    from musai.web.app import app

    moodle = {"aulas1.uach.mx": [], "virtual3.uach.mx": []}
    visited = []

    def read_tiles(professor, *, source, headless=True, on_step=None):
        visited.append(source)
        answer = moodle[source]
        if isinstance(answer, Exception):
            raise answer
        on_step(f"Signing in to {source} as ana…")
        return answer

    real_start = jobs.start

    def start(kind, *, owner, params, work, **kwargs):
        job_id = real_start(kind, owner=owner, params=params, work=work, **kwargs)
        for _ in range(400):
            if not jobs.get(job_id, owner=owner)["running"]:
                return job_id
            __import__("time").sleep(0.01)
        raise AssertionError("the job never finished")

    monkeypatch.setattr(mapping, "read_tiles", read_tiles)
    monkeypatch.setattr(jobs, "start", start)
    email = f"first{__import__('uuid').uuid4().hex[:8]}@uach.mx"
    client = sign_in(TestClient(app, follow_redirects=False), email=email)
    return client, moodle, visited, email


def _professor(sess, email):
    return sess.exec(select(Professor).where(Professor.email == email)).one()


def _bring(client, **data):
    answer = client.post("/courses/bring", data={"username": "ana", "password": "secret", **data})
    assert answer.status_code == 303, answer.text[:300]
    return answer.headers["location"], client.get(answer.headers["location"]).text


def test_one_card_saves_the_password_and_brings_the_courses(newcomer):
    client, moodle, visited, email = newcomer
    page = client.get("/").text
    assert page.count('action="/courses/bring"') == 1 and "Save and get my courses" in page
    assert "Filters" not in page  # nothing to filter yet
    moodle["aulas1.uach.mx"] = [tile("901", _day(CURRENT))]
    location, page = _bring(client)
    assert parse_qs(urlsplit(location).query)["semester"] == [CURRENT]
    assert visited == ["aulas1.uach.mx", "virtual3.uach.mx"]
    assert "Subject 901" in page and "moodle-refresh" in page
    assert "Save and get my courses" not in page
    with Session(engine) as sess:
        assert professors.credential_status(sess, _professor(sess, email).id)["moodle"]["last_ok_at"]


def test_a_wrong_password_is_tried_once_and_asked_for_again(newcomer):
    client, moodle, visited, email = newcomer
    moodle["aulas1.uach.mx"] = SignInRefused("Moodle sign-in failed.")
    _, page = _bring(client)
    assert visited == ["aulas1.uach.mx"]  # the same password on every space could lock the account
    assert "didn&#39;t accept your saved Moodle username or password" in page
    assert "Moodle didn't accept the saved password. Type it again." in page and 'value="ana"' in page
    assert "not accepted last time" in client.get("/settings").text
    # Typing a new one clears the verdict on the old one.
    client.post("/settings/passwords/moodle", data={"username": "ana", "password": "other"})
    assert "not tested yet" in client.get("/settings").text


def test_moodle_being_down_says_nothing_about_the_password(newcomer):
    client, moodle, visited, email = newcomer
    moodle["aulas1.uach.mx"] = MoodleUnavailable("The selected Moodle page is unavailable.")
    moodle["virtual3.uach.mx"] = [tile("902", _day(CURRENT), host="virtual3")]
    _, page = _bring(client)
    assert "aulas1.uach.mx isn&#39;t answering right now" in page and "Subject 902" in page
    with Session(engine) as sess:
        assert not professors.credential_status(sess, _professor(sess, email).id)["moodle"]["refused"]


def test_the_password_is_asked_for_before_anything_opens_moodle(newcomer):
    client, _, visited, _ = newcomer
    answer = client.post("/courses/bring", data={"semester": CURRENT})
    assert answer.status_code == 200 and "Save your Moodle password before refreshing courses." in answer.text
    answer = client.post("/courses/bring", data={"username": "ana.torres", "password": ""})
    assert "A password is required" in answer.text and 'value="ana.torres"' in answer.text
    assert not visited


def test_each_course_goes_to_its_own_term_and_the_old_ones_are_offered(newcomer):
    client, moodle, _, email = newcomer
    old = _day(CURRENT).replace(year=_day(CURRENT).year - 3)
    moodle["aulas1.uach.mx"] = [tile("911", _day(CURRENT)), tile("912", _day(NEXT)), tile("913", old), tile("914")]
    location, page = _bring(client)
    assert "Subject 911" in page and "Subject 914" in page
    assert "1 course left out" in page and "Subject 913" in page and "started " in page
    with Session(engine) as sess:
        prof = _professor(sess, email)
        terms = {course.moodle_course_id: sess.get(Semester, course.semester_id).name
                 for course in professors.courses_owned_by(sess, prof.id)}
    assert terms == {"911": CURRENT, "912": NEXT, "914": CURRENT}
    assert "Other terms:" in page and f"/?semester={NEXT}" in page

    job_id = parse_qs(urlsplit(location).query)["refresh_job"][0]
    # Only courses that refresh really found can be added.
    client.post(f"/courses/bring/{job_id}/others", data={"course": ["aulas1.uach.mx:913", "aulas1.uach.mx:77777"]})
    with Session(engine) as sess:
        mine = {course.moodle_course_id: course.semester_id for course in professors.courses_owned_by(sess, prof.id)}
        assert set(mine) == {"911", "912", "913", "914"} and mine["913"] == mine["911"]
    # Refreshing again keeps every course where it is, and has nothing left to offer.
    _, page = _bring(client)
    assert "left out" not in page
    with Session(engine) as sess:
        assert len(professors.courses_owned_by(sess, prof.id)) == 4


def test_another_professor_cannot_add_from_your_refresh(newcomer, sign_in):
    from musai.web.app import app

    client, moodle, _, _ = newcomer
    moodle["aulas1.uach.mx"] = [tile("921", date(2020, 8, 12))]
    location, _ = _bring(client)
    job_id = parse_qs(urlsplit(location).query)["refresh_job"][0]
    other = sign_in(TestClient(app, follow_redirects=False), email="someone.else@uach.mx")
    assert other.post(f"/courses/bring/{job_id}/others", data={"course": "aulas1.uach.mx:921"}).headers["location"] == "/"
    with Session(engine) as sess:
        assert not professors.courses_owned_by(sess, _professor(sess, "someone.else@uach.mx").id)


def test_between_terms_the_home_shows_the_term_that_has_courses(newcomer):
    client, moodle, _, _ = newcomer
    moodle["aulas1.uach.mx"] = [tile("931", _day(NEXT))]
    _bring(client)
    assert "Subject 931" in client.get("/").text
    asked = client.get(f"/?semester={CURRENT}").text
    assert "Subject 931" not in asked and f"/?semester={NEXT}" in asked


@pytest.mark.parametrize(("starts", "ends", "term"), [
    ("2026-08-10", "2026-12-18", "2026-2"),
    ("2026-08-03", None, "2026-2"),                 # a week before the row's first day of classes
    ("2026-12-16", None, "2027-1"),                 # January's course, opened in December
    ("2026-12-16", "2027-06-15", "2027-1"),
    ("2026-08-10", "2027-08-10", "2026-2"),         # Moodle's own one-year default says nothing
    ("2027-01-11", "2027-06-04", "2027-1"),
    ("2026-06-15", "2026-07-31", "2026-2"),
])
def test_the_term_of_a_moodle_course(starts, ends, term):
    assert semesters.term_of(date.fromisoformat(starts), ends and date.fromisoformat(ends)) == term


@pytest.mark.parametrize(("name", "first"), [("2026-2", "2026-08-10"), ("2026-1", "2026-01-19"), ("2027-1", "2027-01-25"), ("2027-2", "2027-08-09")])
def test_the_suggested_calendar_starts_with_the_classes_not_with_the_calendar(name, first):
    from musai.coursedates import store

    year, term = name.split("-")
    _, starts, ends = semesters.semester_window(date(int(year), 1 if term == "1" else 7, 1))
    assert store.suggest_window(Semester(name=name, starts_on=starts, ends_on=ends))[0] == first


def test_a_failure_is_explained_by_what_actually_happened():
    host = "aulas1.uach.mx"
    assert "username or password" in trouble(SignInRefused("x"), host)
    assert "internet connection" in trouble(RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED at https://x"), host)
    for down in (MoodleUnavailable("x"), RuntimeError("net::ERR_CONNECTION_REFUSED"), RuntimeError("Timeout 25000ms exceeded.")):
        assert "isn't answering" in trouble(down, host)
    assert trouble(MoodleSourceError("odd page"), host).startswith("MUS+AI couldn't read aulas1.uach.mx")


def test_finished_sentences_are_translated_through_their_entry():
    def es(text):
        return i18n.translate(text, "es")

    assert es("Signing in to aulas1.uach.mx as ana…") == "Iniciando sesión en aulas1.uach.mx como ana…"
    assert es("SignInRefused: Moodle sign-in failed. Check the saved password and selected space.").startswith("No se pudo iniciar sesión")
    # A sentence inside another one is translated too; names and numbers stay as they are.
    assert es("The safety check refused this restore, so it cannot proceed. No such course workflow.").endswith("Ese proceso del curso no existe.")
    for data in ("ana: b", "Tarea 1", "Course 5", "ValueError", "3 of 4"):
        assert es(data) == data
    assert i18n.translate("Signing in to aulas1.uach.mx as ana…", "en") == "Signing in to aulas1.uach.mx as ana…"
