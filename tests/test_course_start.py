"""A course MUS+AI never read, asked about in the chat: it is read first, then its activities get a period."""

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai import activitysync
from musai.ai import gemini
from musai.assistant import course_reader, course_start
from musai.db import engine
from musai.grading import queue
from musai.models import Activity, ActivityUnassigned, Course, Partial
from musai.professors import get_or_create
from musai.semesters import ensure_current_semester
from musai.web.app import app  # first: it registers the routes
from musai.web import routes_content, routes_course
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE

ASK = "Cambia el cierre de la Tarea 1 al 15 de enero"


def structure(*sections):
    return {"idc": "7001", "moodle_host": "virtual3.uach.mx", "tabs": [], "sections": [
        {"section": number, "name": name, "hidden": hidden, "activities": [
            {"cmid": str(number * 100 + index), "name": title, "modname": kind, "hidden": False, "grading_method": method}
            for index, (title, kind, method) in enumerate(items)]}
        for number, (name, hidden, items) in enumerate(sections, 1)]}


NEW_COURSE = structure(
    ("Unidad 1", False, [("Tarea 1: My daily routine", "assign", "assistant"), ("Quiz 1", "quiz", "moodle"),
                         ("Avisos", "forum", None)]),
    ("Examen Parcial 1", False, [("Examen parcial 1", "quiz", "moodle")]),
    ("Unidad 2", False, [("Tarea 2", "assign", "assistant")]),
    ("Banco", True, [("Examen final escrito", "quiz", "moodle")]))


@pytest.fixture
def new_course(sign_in, monkeypatch):
    """A course that is only on the list: no activities, no tabs read."""
    with Session(engine, expire_on_commit=False) as sess:
        owner = get_or_create(sess, email="start.owner@uach.mx", full_name="Start Professor")
        term = ensure_current_semester(sess)
        course = Course(professor_id=owner.id, semester_id=term.id, group_code="1-LED-S", subject="Inglés I", level=1,
                        moodle_course_id="7001", moodle_server="virtual3")
        sess.add(course)
        sess.flush()
        for number in (1, 2):
            sess.add(Partial(course_id=course.id, name=f"Parcial {number}", sega_evaluacion=f"PARCIAL {number}"))
        sess.commit()
    reads = []
    monkeypatch.setattr(activitysync, "read", lambda course, professor, *, on_step, **_: (
        reads.append(course.id), on_step("Opening the course…"), NEW_COURSE)[-1])

    def generate(**kwargs):
        raise AssertionError(f"No AI call is needed here: {kwargs['profile'].name}")

    monkeypatch.setattr(gemini, "generate", generate)
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    return client, owner, course, reads


def ask(client, owner, course, prompt):
    client.post(f"/courses/{course.id}/content-assistant/propose",
                data={"csrf": routes_content._csrf(owner.id, course.id), "prompt": prompt})
    return wait(owner.email)


def route(monkeypatch, kind, **answers):
    """The router's answer, then the named model calls' answers."""
    def generate(**kwargs):
        name = kwargs["profile"].name
        if name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": kind}), calls=1)
        assert name in answers, f"Unexpected AI call: {name}"
        return gemini.AiResult(ok=True, text=json.dumps(answers[name]), calls=1)

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)


def test_a_date_on_a_new_course_reads_it_and_asks_where_its_activities_count(new_course, monkeypatch):
    client, owner, course, reads = new_course
    route(monkeypatch, "dates")
    job = ask(client, owner, course, ASK)
    result = job["result"]
    text = result["answer"]["text"]
    assert reads == [course.id] and result["route"] == "mapping" and result["mapping"]["then"] == ASK
    assert "I read your course in Moodle: 6 activities" in text and "Nothing is saved yet" in text
    assert "- **Parcial 1**: " in text and "Tarea 1: My daily routine" in text and "- **Parcial 2**: Tarea 2" in text
    assert "- **Does not count**: Avisos" in text  # an ungraded forum never becomes a zero
    assert "Examen final escrito. Tell me, for example: “Examen final escrito counts in Parcial 2”" in text
    with Session(engine) as sess:
        assert not sess.exec(select(Activity).where(Activity.course_id == course.id, Activity.partial_id.is_not(None))).all()

    url = f"/courses/{course.id}/content-assistant/{job['id']}"
    assert "Approve and go on" in client.get(url).text
    saved = client.post(f"{url}/mapping/apply", data={"csrf": routes_content._csrf(owner.id, course.id)},
                        headers={"HX-Request": "true"}).text
    assert "data-mapping-saved" in saved and f'data-chat-continue data-prompt="{ASK}"' in saved
    with Session(engine) as sess:
        rows = {act.name: act for act in sess.exec(select(Activity).where(Activity.course_id == course.id))}
        periods = {part.id: part.name for part in sess.exec(select(Partial).where(Partial.course_id == course.id))}
    assert periods[rows["Tarea 1: My daily routine"].partial_id] == "Parcial 1"
    assert periods[rows["Tarea 2"].partial_id] == "Parcial 2"
    assert rows["Avisos"].category == "unassigned" and rows["Examen final escrito"].partial_id is None


def test_the_activities_page_suggests_the_same(new_course, monkeypatch):
    client, owner, course, _ = new_course
    route(monkeypatch, "dates")
    job = ask(client, owner, course, ASK)
    with Session(engine) as sess:
        proposal = routes_course._mapping_proposal(sess, course.id, job["result"]["mapping"]["token"]).payload
    page = client.get(f"/courses/{course.id}/activities").text
    assert len(proposal["changes"]) == 5
    for change in proposal["changes"]:
        for field, value in (("partial", change["to"]["period"]), ("category", change["to"]["category"])):
            select_ = re.search(rf'<select name="{field}_{change["activity"]}".*?</select>', page, re.S)[0]
            assert re.search(r'<option value="([^"]*)"[^>]*\bselected\b', select_)[1] == value, change["name"]


def test_an_activity_set_as_not_counting_is_explained(new_course, monkeypatch):
    client, owner, course, _ = new_course
    route(monkeypatch, "dates")
    ask(client, owner, course, ASK)
    with Session(engine) as sess:
        rows = {act.name: act for act in sess.exec(select(Activity).where(Activity.course_id == course.id))}
        first = sess.exec(select(Partial).where(Partial.course_id == course.id)).first()
        rows["Quiz 1"].partial_id = first.id
        sess.add(ActivityUnassigned(activity_id=rows["Tarea 1: My daily routine"].id))
        sess.commit()
    text = ask(client, owner, course, ASK)["result"]["answer"]["text"]
    assert "“Tarea 1” is set as not counting" in text and "“Tarea 1 counts in Parcial 1”" in text


def test_a_failed_read_says_why_and_asks_nothing(new_course, monkeypatch):
    client, owner, course, _ = new_course

    def refuse(*args, **kwargs):
        raise activitysync.CredentialsMissing("Save your Moodle password in Settings first.")

    monkeypatch.setattr(activitysync, "read", refuse)
    route(monkeypatch, "dates")
    client.post(f"/courses/{course.id}/content-assistant/propose",
                data={"csrf": routes_content._csrf(owner.id, course.id), "prompt": ASK})
    job = wait(owner.email, status="failed")
    assert job["result"]["error"] == "Save your Moodle password in Settings first."


def test_a_mapping_request_on_a_new_course_reads_it_first(new_course, monkeypatch):
    client, owner, course, reads = new_course
    route(monkeypatch, "mapping", activity_mapping={"message": "Which one?", "changes": []})
    named = ask(client, owner, course, "Haz que la Tarea 1 cuente en el Parcial 2")
    assert reads == [course.id] and named["result"]["answer"]["text"] == "Which one?"  # Gemini saw the activities
    general = ask(client, owner, course, "Asigna mis actividades a sus parciales")
    assert reads == [course.id] and general["result"]["mapping"]["count"] == 5
    assert "Before changing dates" not in general["result"]["answer"]["text"]


def test_an_empty_course_is_told_apart_from_an_unread_one(new_course, monkeypatch):
    client, owner, course, _ = new_course
    monkeypatch.setattr(activitysync, "read", lambda *args, **kwargs: structure(("Unidad 1", False, [("Hola", "page", None)])))
    route(monkeypatch, "dates")
    result = ask(client, owner, course, ASK)["result"]
    assert result["answer"]["text"] == course_start.EMPTY and "mapping" not in result


@pytest.mark.parametrize("prompt, name, called", [
    (ASK, "Tarea 1: My daily routine", True), (ASK, "Tarea 12", False), ("Mueve la tarea 12", "Tarea 1", False),
    ("Cambia el quiz del viernes", "Quiz: Verb to be", False), ("Cierra el examen final escrito hoy", "Examen final escrito", True),
])
def test_an_activity_is_known_by_its_short_name(prompt, name, called):
    assert course_start.named(prompt, name) is called


def test_grading_finds_an_activity_by_its_short_name():
    records = [{"activity": Activity(id=number, name=name), "action": "draft"} for number, name in
               enumerate(("Tarea 1: My daily routine", "Tarea 2: My last vacation", "Foro: Uno", "Foro: Dos"), 1)]
    assert queue.from_prompt("Califica la Tarea 1", records)["ids"] == [1]
    assert not queue.from_prompt("Califica el foro", records)["ids"]  # two are called that: never a guess
