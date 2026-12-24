"""What a delete or hide card promises (the December 22, 2026 review): the activity's real tab, and never student work."""
import html
import json
import re

import pytest
from sqlmodel import Session

from musai.ai import gemini
from musai.config import settings
from musai.models import Activity, Grade, Partial, Student
from musai.web import routes_content
from tests.test_content_assistant import authoring_snapshot, pilot, wait  # noqa: F401  (fixture)


def _course():
    snapshot = authoring_snapshot()
    snapshot["sections"] = [
        {"id": "9001", "name": "Parcial 1", "number": 1, "visible": True, "modules": ["31"]},
        {"id": "9002", "name": "Parcial 2", "number": 2, "visible": True, "modules": ["32", "33"]}]
    snapshot["quizzes"] = [{"id": "33", "name": "Quiz 1", "section": "9002"}]
    snapshot["activities"] = [
        {"id": "31", "name": "Tarea 1", "module": "assign", "section": "9001", "visible": True},
        {"id": "32", "name": "Tarea 1", "module": "assign", "section": "9002", "visible": True},
        {"id": "33", "name": "Quiz 1", "module": "quiz", "section": "9002", "visible": True}]
    snapshot["backup_activities"] = [{key: row[key] for key in ("id", "name", "module", "section")}
                                     for row in snapshot["activities"]]
    return snapshot


def _ask(pilot, monkeypatch, action, status="done"):  # noqa: F811
    client, engine, (professor_id, course_id, _), writes, current = pilot
    current.clear()
    current.update(_course())
    monkeypatch.setattr(routes_content.gemini, "generate", lambda **_: gemini.AiResult(ok=True, text=json.dumps(
        {"message": "Here is the change.", "actions": [action]})))
    csrf = routes_content._csrf(professor_id, course_id)
    client.post(f"/courses/{course_id}/content-assistant/propose",
                data={"csrf": csrf, "hidden": True, "prompt": "change it"})
    job = wait(settings.owner_email, status=status)
    page = client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    card = page[page.find('id="content-proposal"'):]
    return job, " ".join(html.unescape(re.sub(r"<[^>]+>", " ", card)).split())


@pytest.mark.parametrize("kind", ["remove", "hide", "backup_activity"])
def test_a_card_never_names_another_tab(pilot, monkeypatch, kind):  # noqa: F811
    job, _card = _ask(pilot, monkeypatch, {"kind": kind, "target": "activity:32", "section": "Parcial 1"}, "failed")
    assert "different tab from the one you named" in job["result"]["error"]
    assert not job["result"].get("proposal", {}).get("actions")


@pytest.mark.parametrize("section", [None, "parcial 2"])
@pytest.mark.parametrize("kind", ["remove", "hide", "backup_activity"])
def test_the_card_shows_where_the_activity_really_is(pilot, monkeypatch, kind, section):  # noqa: F811
    job, card = _ask(pilot, monkeypatch, {"kind": kind, "target": "activity:32", **({"section": section} if section else {})})
    assert job["result"]["proposal"]["actions"][0]["section"] == "Parcial 2"
    assert "Tab “Parcial 2”" in card and "Parcial 1" not in card


@pytest.mark.parametrize(("kind", "target"), [("remove", "activity:33"), ("remove_quiz", "quiz:33")])
def test_a_quiz_with_student_grades_is_never_deleted(pilot, monkeypatch, kind, target):  # noqa: F811
    _client, engine, (_, course_id, _), writes, _current = pilot
    with Session(engine) as sess:
        period = Partial(course_id=course_id, name="Parcial 2", sega_evaluacion="PARCIAL 2")
        student = Student(matricula="999001", full_name="Synthetic Student")
        sess.add_all([period, student])
        sess.flush()
        quiz = Activity(course_id=course_id, partial_id=period.id, name="Quiz 1", category="exam", moodle_modname="quiz",
                        moodle_cmid=33)
        sess.add(quiz)
        sess.flush()
        sess.add(Grade(student_id=student.id, activity_id=quiz.id, value=88))
        sess.commit()
    job, _card = _ask(pilot, monkeypatch, {"kind": kind, "target": target}, "failed")
    assert "student grades" in job["result"]["error"]
    assert writes == []


def test_a_deleted_quiz_leaves_the_activities_page(pilot, monkeypatch):  # noqa: F811
    client, engine, (professor_id, course_id, _), writes, _current = pilot
    with Session(engine) as sess:
        quiz = Activity(course_id=course_id, name="Quiz 1", category="exam", moodle_modname="quiz", moodle_cmid=33)
        sess.add(quiz)
        sess.commit()
        quiz_id = quiz.id
    job, _card = _ask(pilot, monkeypatch, {"kind": "remove_quiz", "target": "quiz:33"})
    url = f"/courses/{course_id}/content-assistant/{job['id']}/review"
    for decision in ("approve", "confirm_remove"):
        with Session(engine) as sess:
            assert sess.get(Activity, quiz_id)
        client.post(url, data={"csrf": routes_content._csrf(professor_id, course_id), "decision": decision})
    assert wait(settings.owner_email)["result"]["ok"] and writes == [("remove_quiz", "33")]
    with Session(engine) as sess:
        assert sess.get(Activity, quiz_id) is None


def test_a_quiz_removal_says_student_attempts_go_with_it(pilot, monkeypatch):  # noqa: F811
    client, _engine, (professor_id, course_id, _), _writes, _current = pilot
    job, _card = _ask(pilot, monkeypatch, {"kind": "remove_quiz", "target": "quiz:33"})
    url = f"/courses/{course_id}/content-assistant/{job['id']}"
    client.post(url + "/review", data={"csrf": routes_content._csrf(professor_id, course_id), "decision": "approve"})
    second = client.get(url).text  # the warning keeps a row of its own
    assert "with any attempts students made" in second and "data-short" not in second
