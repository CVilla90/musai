"""Every card the chat offers can be approved in the same course (found live, December 21, 2026).

In the owner's Capacitación testing courses the chat offered dates, weights, partials, backup, restore and home
page cards whose Approve answered 409. Offer and approval now follow one rule; SEGA and messages stay closed
there, and the chat says so instead of offering a card.
"""
from html import unescape

import pytest
from sqlmodel import Session, select

from musai import moodle_spaces
from musai.assistant import course_backups, course_messages, course_restores, course_sega
from musai.db import engine
from musai.models import Course, Partial, Professor
from musai.web import deps, routes_content
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)

CLOSED = "This Moodle workflow is unavailable"
OPEN = ["dates/apply", "weights/apply", "partials/apply", "home/apply", "backup/start", "restore/check", "restore/run"]


@pytest.fixture
def test_space(weighted_course, monkeypatch):  # noqa: F811
    client, course_id, period, *_ = weighted_course
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        course.moodle_env, course.moodle_server = "staging", "capacitacion"
        sess.add(course)
        sess.commit()
        professor = sess.get(Professor, course.professor_id)
        partial = sess.get(Partial, period)
    monkeypatch.setattr(deps, "capacitacion_access", lambda professor, sess=None: True)

    def testing(on):
        for module in (deps, moodle_spaces):
            monkeypatch.setattr(module, "capacitacion_testing", lambda professor, course: on)

    return client, professor, course, partial, testing


def _post(client, professor, course, path):
    return client.post(f"/courses/{course.id}/content-assistant/987654321/{path}", headers={"HX-Request": "true"},
                       data={"csrf": routes_content._csrf(professor.id, course.id), "archive": "x", "typed": "x",
                             "confirm_restore": "x", "choice": "x", "shown": "x"})


@pytest.mark.parametrize("path", OPEN)
def test_an_approve_opens_exactly_where_its_card_is_offered(test_space, path):
    client, professor, course, _partial, testing = test_space
    testing(True)
    assert CLOSED not in _post(client, professor, course, path).text  # past the gate: this turn doesn't exist
    testing(False)
    refused = _post(client, professor, course, path)
    assert refused.status_code == 409 and CLOSED in refused.text


def test_the_management_page_follows_the_same_rule(test_space):
    client, _professor, course, _partial, testing = test_space
    testing(True)
    assert client.get(f"/courses/{course.id}/transfer").status_code == 200
    testing(False)
    assert client.get(f"/courses/{course.id}/transfer").status_code == 409


def test_a_course_where_backups_are_closed_gets_no_card(test_space):
    _client, professor, course, _partial, testing = test_space
    testing(False)
    backup = course_backups.propose(professor=professor, course=course, lang="en", chat_job=1)
    restore = course_restores.propose(professor=professor, course=course, prompt="restore", lang="en", chat_job=1)
    for result in (backup, restore):
        assert course_backups.UNAVAILABLE in result["answer"]["text"]
    assert not backup.get("backup") and not restore.get("restore")


def test_a_test_course_never_gets_a_sega_or_message_card(test_space):
    client, professor, course, partial, testing = test_space
    testing(True)
    sega = course_sega.propose(professor=professor, course=course, partial=partial, prompt="send", lang="en", chat_job=1)
    assert course_sega.TEST_COURSE in unescape(sega["answer"]["text"]) and not sega.get("sega")
    message = course_messages.propose(professor=professor, course=course, prompt="write to them", lang="en",
                                      conversation=[], chat_job=1, on_step=lambda m: None)
    assert course_messages.UNAVAILABLE in message["answer"]["text"] and not message.get("message")
    for path in ("sega/check", "sega/save", "message/send"):
        assert _post(client, professor, course, path).status_code in (409, 422), path
