"""The Course Assistant moves activities between periods and categories (December 13, 2026).

Routing, validation against the course, approval from the chat card (task 23 step 3) or the
review page, and the shared save path both use.
"""
import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.ai import gemini
from musai.assistant import course_reader
from musai.db import engine
from musai.grading import mapping_prompt
from musai.grading.mapping_changes import MappingError
from musai.models import Activity, ActivityUnassigned, AuditLog, Course, GradebookProposal, Partial
from musai.professors import get_or_create
from musai.semesters import ensure_current_semester
from musai.web.app import app
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE


@pytest.mark.parametrize("prompt", [
    "Avisos no cuenta para la calificación",
    "mueve Quiz 3 al Parcial 2",
    "Move the Reading quiz to Partial 1",
    "pon el foro de bienvenida en la categoría examen",
    "Avisos doesn't count",
    "cambia la ponderación del foro a especial",
    "Count the Unit 3 forum in Parcial 2",
])
def test_period_and_category_requests_reach_the_router(prompt):
    """The router sorts them (task 23 step 3); no command skips it with a mapping word in it."""
    assert course_reader.needs_router(prompt)


STATE = {
    "periods": {"7": "Parcial 1", "8": "Parcial 2", "EXTRAORDINARIO": "Extraordinario", "unassigned": "Unassigned"},
    "categories": {"default": "Default", "unassigned": "Unassigned", "general": "General", "exam": "Exam"},
    "activities": {
        1: {"id": 1, "name": "Avisos", "type": "forum", "period": "7", "category": "general"},
        2: {"id": 2, "name": "Quiz 3", "type": "quiz", "period": "7", "category": "exam"},
    },
}


def _answer(*changes, message="Ready"):
    return json.dumps({"message": message, "changes": list(changes)})


def test_validation_builds_from_to_rows_and_drops_no_ops():
    out = mapping_prompt.validated(_answer({"activity": 1, "period": "unassigned", "category": "general"},
                                           {"activity": 2, "period": "7", "category": "exam"}), STATE)
    assert out["changes"] == [{"activity": 1, "name": "Avisos", "from": {"period": "7", "category": "general"},
                               "to": {"period": "unassigned", "category": "unassigned"}}]


@pytest.mark.parametrize("change, message", [
    ({"activity": 99, "period": "7", "category": "exam"}, "once"),
    ({"activity": 2, "period": "42", "category": "exam"}, "grading period"),
    ({"activity": 2, "period": "8", "category": "bonus"}, "category"),
])
def test_validation_refuses_anything_outside_the_course(change, message):
    with pytest.raises(MappingError, match=message):
        mapping_prompt.validated(_answer(change), STATE)
    with pytest.raises(MappingError, match="once"):
        mapping_prompt.validated(_answer({"activity": 2, "period": "8", "category": "exam"},
                                         {"activity": 2, "period": "7", "category": "exam"}), STATE)
    with pytest.raises(MappingError, match="could not read"):
        mapping_prompt.validated("not json", STATE)


@pytest.fixture
def mapped_course():
    with Session(engine, expire_on_commit=False) as sess:
        owner = get_or_create(sess, email="mapping.owner@uach.mx", full_name="Mapping Professor")
        term = ensure_current_semester(sess)
        course = Course(professor_id=owner.id, semester_id=term.id, group_code="1-LED-Z", subject="Inglés I",
                        level=1, moodle_course_id="9999", moodle_server="virtual3")
        sess.add(course)
        sess.flush()
        first = Partial(course_id=course.id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        second = Partial(course_id=course.id, name="Parcial 2", sega_evaluacion="PARCIAL 2")
        sess.add_all([first, second])
        sess.flush()
        avisos = Activity(course_id=course.id, name="Avisos", category="general", partial_id=first.id,
                          moodle_modname="forum")
        quiz = Activity(course_id=course.id, name="Quiz 3", category="exam", partial_id=first.id,
                        moodle_modname="quiz")
        sess.add_all([avisos, quiz])
        sess.commit()
        return owner, course, first, second, avisos, quiz


def _chat(monkeypatch, *changes, message="Ready"):
    """The router answers "mapping"; the mapping call answers `changes`. Returns what it saw."""
    seen = {}

    def generate(**kwargs):
        if kwargs["profile"].name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": "mapping"}), calls=1)
        assert kwargs["profile"].name == "activity_mapping"
        seen.update(json.loads(kwargs["contents"]))
        return gemini.AiResult(ok=True, text=_answer(*changes, message=message), calls=1)

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    return seen


def _ask(client, owner, course, csrf, prompt):
    client.post(f"/courses/{course.id}/content-assistant/propose", data={"csrf": csrf, "prompt": prompt})
    return wait(owner.email)


def test_the_chat_proposes_and_saves_only_after_approval(sign_in, monkeypatch, mapped_course):
    owner, course, first, second, avisos, quiz = mapped_course
    seen = _chat(monkeypatch, {"activity": avisos.id, "period": "unassigned", "category": "unassigned"},
                 {"activity": quiz.id, "period": str(second.id), "category": "exam"})
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    csrf = routes_content._csrf(owner.id, course.id)
    job = _ask(client, owner, course, csrf, "Avisos no cuenta y mueve Quiz 3 al Parcial 2")
    result = job["result"]
    assert result["route"] == "mapping" and result["mapping"]["count"] == 2 and not result["mapping"]["saved"]
    assert {a["name"] for a in seen["activities"]} == {"Avisos", "Quiz 3"}
    assert seen["reply_language"] == "English"
    text = result["answer"]["text"]
    assert "Nothing is saved yet" in text and "**Avisos**: Parcial 1 · General → Does not count" in text
    assert "**Quiz 3**: Parcial 1 · Exam → Parcial 2 · Exam" in text
    review_url = result["answer"]["review_url"]
    token = result["mapping"]["token"]
    assert review_url == f"/courses/{course.id}/activities/proposal/{token}"
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-mapping-apply" in card and "data-answer-review" in card
    page = client.get(review_url)  # the same proposal, on the Activities page
    assert "Does not count" in page.text and "Parcial 2 · Exam" in page.text
    with Session(engine) as sess:  # nothing saved yet
        assert sess.get(Activity, quiz.id).partial_id == first.id

    apply = f"/courses/{course.id}/content-assistant/{job['id']}/mapping/apply"
    assert client.post(apply, data={"csrf": "wrong"}, headers={"HX-Request": "true"}).status_code == 403
    saved = client.post(apply, data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert saved.status_code == 200 and "data-mapping-saved" in saved.text
    assert f'delete:a[data-answer-review][href$="/activities/proposal/{token}"]' in saved.text
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id == second.id
        assert sess.get(Activity, avisos.id).partial_id is None
        assert sess.get(ActivityUnassigned, avisos.id) is not None
        row = sess.exec(select(AuditLog).where(AuditLog.action == "activity_mapping_changed",
                                               AuditLog.target == str(course.id))).one()
        assert not row.dry_run and row.actor == owner.email
    after = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-mapping-saved" in after and "data-mapping-apply" not in after and "data-answer-review" not in after
    again = client.post(apply, data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-mapping-refused" in again.text and "already saved" in again.text
    assert client.get(review_url).status_code == 404  # single use


def test_the_review_page_still_approves_a_chat_proposal(sign_in, monkeypatch, mapped_course):
    owner, course, first, second, avisos, quiz = mapped_course
    _chat(monkeypatch, {"activity": quiz.id, "period": str(second.id), "category": "exam"})
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    csrf = routes_content._csrf(owner.id, course.id)
    job = _ask(client, owner, course, csrf, "mueve Quiz 3 al Parcial 2")
    review_url = job["result"]["answer"]["review_url"]
    assert client.post(review_url, data={"csrf": "wrong"}).status_code == 403
    saved = client.post(review_url, data={"csrf": csrf, "decision": "approve"})
    assert saved.status_code == 303 and saved.headers["location"].endswith("/activities?saved=1")
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id == second.id
    # Reloading the chat shows the saved card: no Approve, no link to the spent review page.
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-mapping-saved" in card
    assert "data-mapping-apply" not in card and "data-answer-review" not in card
    memo = routes_content._job(owner.email, course.id, job["id"])["result"]["proposal"]["memo"]
    assert memo.startswith("Mapping changes saved:")
    # The card's Approve finds the proposal gone and says so; nothing is saved twice.
    gone = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/mapping/apply",
                       data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-mapping-refused" in gone.text


def test_declining_on_the_review_page_retires_the_chat_card(sign_in, monkeypatch, mapped_course):
    """Codex's December 18 report: a review-page decision left Approve and a dead link in the chat."""
    owner, course, first, second, avisos, quiz = mapped_course
    _chat(monkeypatch, {"activity": quiz.id, "period": str(second.id), "category": "exam"})
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    csrf = routes_content._csrf(owner.id, course.id)
    job = _ask(client, owner, course, csrf, "mueve Quiz 3 al Parcial 2")
    review_url = job["result"]["answer"]["review_url"]
    declined = client.post(review_url, data={"csrf": csrf, "decision": "decline"})
    assert declined.status_code == 303
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-mapping-declined" in card and "Nothing was saved" in card
    assert "data-mapping-apply" not in card and "data-answer-review" not in card
    result = routes_content._job(owner.email, course.id, job["id"])["result"]
    assert result["mapping"]["declined"] and not result["mapping"]["saved"]
    assert result["proposal"]["memo"].startswith("Mapping changes declined, nothing saved:")
    gone = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/mapping/apply",
                       data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-mapping-refused" in gone.text
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id == first.id


def test_settling_touches_only_the_turn_that_made_the_proposal(sign_in, monkeypatch, mapped_course):
    from musai.assistant import course_mapping

    owner, course, first, second, avisos, quiz = mapped_course
    _chat(monkeypatch, {"activity": quiz.id, "period": str(second.id), "category": "exam"})
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    job = _ask(client, owner, course, routes_content._csrf(owner.id, course.id), "mueve Quiz 3 al Parcial 2")
    token = job["result"]["mapping"]["token"]
    course_mapping.settle(job["id"], owner=owner.email, token="0" * 32, saved=True)  # another proposal
    course_mapping.settle(job["id"], owner="someone.else@uach.mx", token=token, saved=True)  # not theirs
    course_mapping.settle(None, owner=owner.email, token=token, saved=True)  # an older proposal
    result = routes_content._job(owner.email, course.id, job["id"])["result"]
    assert not result["mapping"]["saved"] and result["answer"]["review_url"]


def test_a_stale_proposal_is_refused(sign_in, monkeypatch, mapped_course):
    owner, course, first, second, avisos, quiz = mapped_course
    _chat(monkeypatch, {"activity": quiz.id, "period": str(second.id), "category": "exam"})
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    csrf = routes_content._csrf(owner.id, course.id)
    job = _ask(client, owner, course, csrf, "mueve Quiz 3 al Parcial 2")
    review_url = job["result"]["answer"]["review_url"]
    with Session(engine) as sess:
        row = sess.get(Activity, quiz.id)
        row.category = "general"
        sess.add(row)
        sess.commit()
    refused = client.post(review_url, data={"csrf": csrf, "decision": "approve"})
    assert refused.status_code == 409 and "changed since this proposal" in refused.text
    card = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/mapping/apply",
                       data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-mapping-refused" in card.text and "changed since this proposal" in card.text
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id == first.id
        token = review_url.rsplit("/", 1)[1]
        assert sess.get(GradebookProposal, token) is not None
    # A mapping token is not a Gradebook proposal.
    assert client.get(f"/courses/{course.id}/grades/review/{token}").status_code == 404


def test_a_question_back_or_no_change_gets_no_card(sign_in, monkeypatch, mapped_course):
    owner, course, first, second, avisos, quiz = mapped_course
    _chat(monkeypatch, message="Which quiz do you mean?")
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    csrf = routes_content._csrf(owner.id, course.id)
    job = _ask(client, owner, course, csrf, "Move the quiz to another period")
    assert job["result"]["answer"]["text"] == "Which quiz do you mean?" and "mapping" not in job["result"]
    _chat(monkeypatch, {"activity": quiz.id, "period": str(first.id), "category": "exam"}, message="")
    job = _ask(client, owner, course, csrf, "Quiz 3 counts in Parcial 1")
    assert "already count there" in job["result"]["answer"]["text"] and "mapping" not in job["result"]
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-mapping-apply" not in card


def test_the_activities_page_gets_the_last_whole_course_read_time(sign_in, mapped_course):
    """Asked by Codex for 22G: the Activities page names when Moodle was last read in full."""
    from datetime import datetime, timedelta

    from musai.coursedates import store as dates_store
    from musai.coursedates.scheduled_grading import local_time
    from musai.models import CourseSchedule

    owner, course, *_ = mapped_course
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    page = client.get(f"/courses/{course.id}/activities")
    assert page.status_code == 200 and page.context["snapshot_read_label"] == ""  # never read
    snapshot = {"sections": [{"section": 0, "name": "General", "activities": []}], "moodle_host": "virtual3.uach.mx"}
    with Session(engine) as sess:
        dates_store.save_snapshot(sess, course.id, snapshot)
        row = sess.exec(select(CourseSchedule).where(CourseSchedule.course_id == course.id)).one()
        row.read_at = full = datetime(2026, 12, 18, 20, 5)
        sess.add(row)
        sess.commit()
        dates_store.save_snapshot(sess, course.id, snapshot, update_read_at=False)  # a filtered read
    label = client.get(f"/courses/{course.id}/activities").context["snapshot_read_label"]
    assert label == local_time(full) == "2026-12-18 14:05"  # campus time, not the filtered read's
    assert local_time(full + timedelta(minutes=1)) != label
