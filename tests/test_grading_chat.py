"""Grading through the Course Assistant chat (task 23, step 4).

The chat runs the Grades page's preview (nothing saved in Moodle), shows the drafts, and saves only
after the card's second confirmation, through the Grades page's own live run.
"""
import pytest
from sqlmodel import Session

from musai import jobs
from musai.ai import gemini
from musai.assistant import course_grading
from musai.db import engine
from musai.grading import queue, quiz_drafts, quiz_writer, status
from musai.models import Activity
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content, routes_course, routes_grader
from musai.assistant import course_reader
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE  # the real router, captured before conftest stubs it
from tests.test_grading_queue import course_queue  # noqa: F401  (fixture)

PLAN = {"full_name": "John Doe", "matricula": "684215", "proposed_grade": 8.5, "maximum_points": 10, "proposed_feedback": "Good work."}


@pytest.mark.parametrize("prompt", ["Grade the Examen Extraordinario 1", "califica el quiz 2",
                                    "¿Puedes calificar la tarea 3?", "please grade homework 2 for Ana"])
def test_grading_requests_are_recognized(prompt):
    assert queue.is_grading_prompt(prompt)


def _drafts(monkeypatch, calls, *, plans=(PLAN,)):
    monkeypatch.setattr(routes_grader.credentials, "resolve_for_professor", lambda *_: object())

    def draft(course, activity, identity, **kwargs):
        calls.append((activity.id, kwargs["student"], kwargs.get("for_save", False)))
        return {"plans": [dict(plan) for plan in plans], "unavailable": []}

    monkeypatch.setattr(quiz_drafts, "draft", draft)


def _ask(client, professor, course, prompt):
    client.post(f"/courses/{course.id}/content-assistant/propose",
                data={"csrf": routes_content._csrf(professor.id, course.id), "prompt": prompt})
    return wait(professor.email)


def test_the_chat_previews_grading_and_saves_only_after_the_second_confirmation(course_queue, monkeypatch):  # noqa: F811
    client, professor, course, quiz, auto = course_queue
    calls = []
    _drafts(monkeypatch, calls)
    job = _ask(client, professor, course, "Grade the Examen Extraordinario 1 only for student John Doe.")
    result = job["result"]
    assert result["route"] == "grading" and calls == [(quiz.id, "John Doe", True)]  # with what saving needs
    card = result["grading"]
    text = result["answer"]["text"]
    assert "**Grading preview.** Nothing is saved in Moodle yet." in text and "Only for John Doe." in text
    assert "**Examen Extraordinario 1**: 1 mark drafted" in text and "John Doe: **8.5/10**" in text
    assert card["targets"] == {str(quiz.id): ["draft", 81, "quiz"]} and card["approval"]
    preview = jobs.get(card["preview"], owner=professor.email)
    assert preview["kind"] == routes_grader.QUEUE_KIND and preview["params"]["mode"] == "preview"
    assert preview["params"]["origin"] == "assistant" and not preview["params"].get("live_grading")
    assert result["answer"]["review_url"] == f"/courses/{course.id}/grader?job_id={card['preview']}"

    page = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-grading-apply" in page and "data-grading-confirm" in page

    apply = f"/courses/{course.id}/content-assistant/{job['id']}/grading/apply"
    csrf = routes_content._csrf(professor.id, course.id)
    started = []
    monkeypatch.setattr(routes_grader, "_start_queue",
                        lambda professor, course, targets, student, *, apply, origin, approved:
                        started.append((targets, student, apply, origin, approved)) or 77)
    assert client.post(apply, data={"csrf": "nope", "confirm_grading": "save"}).status_code == 403
    assert client.post(apply, data={"csrf": csrf}).status_code == 409  # no second confirmation
    assert not started
    done = client.post(apply, data={"csrf": csrf, "confirm_grading": "save"}, headers={"HX-Request": "true"})
    assert done.status_code == 200 and "data-grading-started" in done.text
    assert started == [({quiz.id: ("draft", 81, "quiz")}, "John Doe", True, "assistant",
                        {quiz.id: {"plans": [PLAN], "unavailable": []}})]
    after = jobs.get(job["id"], owner=professor.email)["result"]
    assert after["grading"]["applied"] == 77
    assert after["proposal"]["memo"].startswith("Grading confirmed, saving the marks in Moodle:")
    # Once used, the card cannot start a second run.
    assert client.post(apply, data={"csrf": csrf, "confirm_grading": "save"}).status_code == 409
    assert len(started) == 1


def test_saving_puts_the_previewed_marks_in_moodle_and_never_grades_again(course_queue, monkeypatch):  # noqa: F811
    """The AI answers a little differently each time, and work arrives in between: what was seen is what is saved."""
    client, professor, course, quiz, _ = course_queue
    drafted, saved = [], []
    _drafts(monkeypatch, drafted)
    monkeypatch.setattr(quiz_writer, "save_marks", lambda course, activity, identity, plans, on_step:
                        saved.extend(plans) or {"saved": plans, "uncertain": 0})
    monkeypatch.setattr(routes_course, "_gradebook_work", lambda *args, **kwargs: {
        "ok": True, "matched_activity_ids": [quiz.id], "captured_students": {quiz.id: ["684215"]}})
    monkeypatch.setattr(status, "read", lambda *args, **kwargs: {})
    job = _ask(client, professor, course, "Grade the Examen Extraordinario 1")
    monkeypatch.setattr(quiz_drafts, "draft", lambda *args, **kwargs: pytest.fail("must not grade again"))
    page = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "Save these marks in Moodle." in page
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/grading/apply",
                       data={"csrf": routes_content._csrf(professor.id, course.id), "confirm_grading": "save"},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200
    run = wait(professor.email, kind=routes_grader.QUEUE_KIND)
    assert run["params"]["live_grading"] and saved == [PLAN]
    assert run["result"]["activities"][str(quiz.id)]["state"] == "moodle_captured"


def test_a_preview_without_what_saving_needs_must_be_asked_again(course_queue, monkeypatch):  # noqa: F811
    client, professor, course, _quiz, _ = course_queue
    _drafts(monkeypatch, [], plans=({key: value for key, value in PLAN.items() if key != "matricula"},))
    job = _ask(client, professor, course, "Grade the Examen Extraordinario 1")
    refused = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/grading/apply",
                          data={"csrf": routes_content._csrf(professor.id, course.id), "confirm_grading": "save"})
    assert refused.status_code == 409 and "Ask again" in refused.text


def test_a_changed_activity_refuses_the_saved_preview(course_queue, monkeypatch):  # noqa: F811
    client, professor, course, quiz, _ = course_queue
    _drafts(monkeypatch, [])
    job = _ask(client, professor, course, "Grade the Examen Extraordinario 1")
    with Session(engine) as sess:
        sess.get(Activity, quiz.id).moodle_cmid = 99
        sess.commit()
    monkeypatch.setattr(routes_grader, "_start_queue", lambda *args, **kwargs: pytest.fail("must not start"))
    refused = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/grading/apply",
                          data={"csrf": routes_content._csrf(professor.id, course.id), "confirm_grading": "save"})
    assert refused.status_code == 409


def test_activities_graded_in_moodle_are_named_not_graded(course_queue, monkeypatch):  # noqa: F811
    client, professor, course, _, auto = course_queue
    monkeypatch.setattr(routes_grader, "_start_queue", lambda *args, **kwargs: pytest.fail("must not start"))
    job = _ask(client, professor, course, "Grade Vocabulary check")
    result = job["result"]
    assert "graded in Moodle or by hand" in result["answer"]["text"] and not result.get("grading")


def test_an_inexact_name_is_matched_by_gemini_from_the_course_list(course_queue, monkeypatch):  # noqa: F811
    client, professor, course, quiz, _ = course_queue
    seen = {}

    def generate(**kwargs):
        seen.update(kwargs)
        return gemini.AiResult(ok=True, text='{"activities": ["%d"], "student": ""}' % quiz.id, calls=1)

    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    _drafts(monkeypatch, [])
    job = _ask(client, professor, course, "califica el extraordinario")
    assert seen["profile"].name == "course_grading"
    import json

    sent = json.loads(seen["contents"])
    assert {"id": str(quiz.id), "name": "Examen Extraordinario 1"} in sent["activities"]
    assert "John" not in seen["contents"]  # names and ids only: no student work or marks
    assert job["result"]["grading"]["targets"] == {str(quiz.id): ["draft", 81, "quiz"]}


def test_a_busy_course_says_so_and_starts_nothing(course_queue, monkeypatch):  # noqa: F811
    client, professor, course, quiz, _ = course_queue
    monkeypatch.setattr(routes_grader, "preview_from_chat", lambda *args, **kwargs: None)
    job = _ask(client, professor, course, "Grade the Examen Extraordinario 1")
    assert job["result"]["answer"]["text"] == course_grading.BUSY and not job["result"].get("grading")


def test_grading_runs_record_their_mode():
    assert routes_grader.grading_mode({1: ("draft", 1, "quiz")}, apply=False) == "preview"
    assert routes_grader.grading_mode({1: ("check", 1, "quiz")}, apply=False) == "gradebook_check"
    assert routes_grader.grading_mode({1: ("draft", 1, "quiz"), 2: ("check", 2, "quiz")}, apply=False) == \
        "preview_and_check"
    assert routes_grader.grading_mode({1: ("draft", 1, "quiz")}, apply=True) == "live"


def test_natural_phrasing_reaches_grading_through_the_router(course_queue, monkeypatch):  # noqa: F811
    """"I need you to grade …" is not the "Grade …" form: the router sends it to grading (task 23 step 4)."""
    client, professor, course, quiz, _ = course_queue
    prompt = "I need you to grade the make-up exam"
    assert not queue.is_grading_prompt(prompt) and course_reader.needs_router(prompt)

    def generate(**kwargs):
        if kwargs["profile"].name == "course_router":
            return gemini.AiResult(ok=True, text='{"kind": "grading"}', calls=1)
        assert kwargs["profile"].name == "course_grading"
        return gemini.AiResult(ok=True, text='{"activities": ["%d"], "student": ""}' % quiz.id, calls=1)

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    _drafts(monkeypatch, [])
    job = _ask(client, professor, course, prompt)
    assert job["result"]["route"] == "grading"
    assert job["result"]["grading"]["targets"] == {str(quiz.id): ["draft", 81, "quiz"]}


def test_the_preview_says_an_activity_in_recovery_cannot_be_saved(course_queue, monkeypatch):  # noqa: F811
    """It used to draft the mark and offer Save, which then refused (found live, December 21, 2026)."""
    from musai.grading import automatic

    client, professor, course, quiz, _auto = course_queue
    calls = []
    _drafts(monkeypatch, calls)
    monkeypatch.setattr(routes_grader, "protected_activity_ids", lambda sess, course_id: {quiz.id})
    result = _ask(client, professor, course, "Grade the Examen Extraordinario 1 only for student John Doe.")["result"]
    assert calls == [] and automatic.IN_RECOVERY in result["answer"]["text"]
    assert not result["grading"].get("approval")
