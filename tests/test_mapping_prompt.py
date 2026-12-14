"""The Course Assistant moves activities between periods and categories (December 13, 2026).

Recognition, validation against the course, approval with a from → to card, and the shared
save path the Activities page also uses.
"""
import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.ai import gemini
from musai.db import engine
from musai.grading import mapping_prompt
from musai.grading.mapping_changes import MappingError
from musai.models import Activity, ActivityUnassigned, AuditLog, Course, GradebookProposal, Partial
from musai.professors import get_or_create
from musai.semesters import ensure_current_semester
from musai.web.app import app
from musai.web import routes_content


@pytest.mark.parametrize("prompt", [
    "Avisos no cuenta para la calificación",
    "mueve Quiz 3 al Parcial 2",
    "Move the Reading quiz to Partial 1",
    "pon el foro de bienvenida en la categoría examen",
    "Avisos doesn't count",
    "cambia la ponderación del foro a especial",
])
def test_period_and_category_requests_are_recognized(prompt):
    assert mapping_prompt.recognized(prompt)


@pytest.mark.parametrize("prompt", [
    "crea una pestaña Parcial 2 con un foro",
    "mueve el quiz a la pestaña Unidad 3",
    "califica las tareas del parcial 2",
    "cambia la fecha del quiz del parcial 1",
    "Create a quiz about greetings",
])
def test_other_requests_go_elsewhere(prompt):
    assert not mapping_prompt.recognized(prompt)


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


def test_the_assistant_proposes_and_saves_only_after_approval(sign_in, monkeypatch, mapped_course):
    owner, course, first, second, avisos, quiz = mapped_course
    seen = {}

    def generate(**kwargs):
        seen.update(json.loads(kwargs["contents"]))
        return gemini.AiResult(ok=True, text=_answer(
            {"activity": avisos.id, "period": "unassigned", "category": "unassigned"},
            {"activity": quiz.id, "period": str(second.id), "category": "exam"}))

    monkeypatch.setattr(gemini, "generate", generate)
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    csrf = routes_content._csrf(owner.id, course.id)
    sent = client.post(f"/courses/{course.id}/content-assistant/propose",
                       data={"csrf": csrf, "prompt": "Avisos no cuenta y mueve Quiz 3 al Parcial 2"})
    assert sent.status_code == 303
    review_url = sent.headers["location"]
    assert re.fullmatch(rf"/courses/{course.id}/activities/proposal/[0-9a-f]{{32}}", review_url)
    assert {a["name"] for a in seen["activities"]} == {"Avisos", "Quiz 3"}
    page = client.get(review_url)
    assert "btn-change" in page.text and "Does not count" in page.text and "Parcial 2 · Exam" in page.text
    with Session(engine) as sess:  # nothing saved yet
        assert sess.get(Activity, quiz.id).partial_id == first.id

    assert client.post(review_url, data={"csrf": "wrong"}).status_code == 403
    saved = client.post(review_url, data={"csrf": csrf, "decision": "approve"})
    assert saved.status_code == 303 and saved.headers["location"].endswith("/activities?saved=1")
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id == second.id
        assert sess.get(Activity, avisos.id).partial_id is None
        assert sess.get(ActivityUnassigned, avisos.id) is not None
        row = sess.exec(select(AuditLog).where(AuditLog.action == "activity_mapping_changed",
                                               AuditLog.target == str(course.id))).one()
        assert not row.dry_run and row.actor == owner.email
    assert client.get(review_url).status_code == 404  # single use


def test_a_stale_proposal_is_refused(sign_in, monkeypatch, mapped_course):
    owner, course, first, second, avisos, quiz = mapped_course
    monkeypatch.setattr(gemini, "generate", lambda **_: gemini.AiResult(ok=True, text=_answer(
        {"activity": quiz.id, "period": str(second.id), "category": "exam"})))
    client = sign_in(TestClient(app, follow_redirects=False), email=owner.email)
    csrf = routes_content._csrf(owner.id, course.id)
    review_url = client.post(f"/courses/{course.id}/content-assistant/propose",
                             data={"csrf": csrf, "prompt": "mueve Quiz 3 al Parcial 2"}).headers["location"]
    with Session(engine) as sess:
        row = sess.get(Activity, quiz.id)
        row.category = "general"
        sess.add(row)
        sess.commit()
    refused = client.post(review_url, data={"csrf": csrf, "decision": "approve"})
    assert refused.status_code == 409 and "changed since this proposal" in refused.text
    with Session(engine) as sess:
        assert sess.get(Activity, quiz.id).partial_id == first.id
        token = review_url.rsplit("/", 1)[1]
        assert sess.get(GradebookProposal, token) is not None
    # A mapping token is not a Gradebook proposal.
    assert client.get(f"/courses/{course.id}/grades/review/{token}").status_code == 404
