"""Task 23 step 1: questions answered in the Course Assistant chat, read-only."""

import json
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session

from musai import db, jobs
from musai.ai import gemini
from musai.assistant import course_reader
from musai.config import settings
from musai.models import Course, JobRequest, Partial, Professor, ScheduledGradingRun, UsageEvent
from musai.semesters import ensure_current_semester
from musai.web import routes_content
from tests.test_content_assistant import pilot, wait  # noqa: F401  (pytest fixture)

#: The real router, captured before `conftest` replaces it for every other test.
REAL_ROUTE = course_reader.route


@pytest.fixture
def router(monkeypatch):
    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)


def fake_gemini(monkeypatch, *, route="question", answer="**Week 1** has one quiz.", reader_tools=("course_contents",)):
    """Router, reader and proposer in one fake, recording which profile was called."""
    calls = []

    def generate(**kwargs):
        profile = kwargs["profile"].name
        calls.append(profile)
        if profile == "course_router":
            if route is None:
                return gemini.AiResult(ok=False, reason="transient", calls=1)
            return gemini.AiResult(ok=True, text=json.dumps({"kind": route}), calls=1, tokens_in=90, tokens_out=3)
        if profile == "course_reader":
            tools = {tool.__name__: tool for tool in kwargs["tools"]}
            assert {"course_contents", "date_plan", "scheduled_work", "read_help_topic", "at_risk"} <= set(tools)
            used = [name for name in reader_tools]
            for name in used:
                calls.append(("tool", name, tools[name]()))
            return gemini.AiResult(ok=True, text=answer, tools=used, calls=1, tokens_in=900, tokens_out=40)
        request = json.loads(kwargs["contents"])["professor_request"]
        calls.append(("proposer", request))
        return gemini.AiResult(ok=True, text=json.dumps({"message": "Ready", "actions": [
            {"kind": "section", "name": "abc"}]}))

    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    return calls


def test_commands_and_questions_are_told_apart_without_ai():
    for command in ("Add a quiz on Unit 3", "Crea una pestaña de bienvenida", "Por favor, agrega un foro",
                    "Hide the Unit 2 forum", "Schedule Outside quiz and allow one attempt", "Créame un banner"):
        assert course_reader.is_command(command), command
    for not_command in ("Show me who is at risk", "¿Quién va reprobando?", "What is in Week 3?",
                        "Dime cuándo cierra el quiz", "Give me the list of hidden activities"):
        assert not course_reader.is_command(not_command), not_command
    for question in ("¿Qué categorías tiene el Parcial 1?", "What categories does Parcial 1 have?",
                     "Cuándo cierra el quiz 3", "How do I give one student an extra attempt?",
                     "¿Puedes decirme quién no entregó?"):
        assert course_reader.looks_like_question(question), question
    for command in ("Can you grade Homework 3?", "Move the forum to Parcial 2", "Grade Homework 3 for all students"):
        assert not course_reader.looks_like_question(command), command


def test_a_question_is_answered_in_the_chat_and_writes_nothing(pilot, router, monkeypatch):  # noqa: F811
    client, _, (professor_id, course_id, _prod), writes, current = pilot
    current["sections"].append({"id": "123", "number": 1, "name": "Week 1", "visible": True})
    current["activities"] = [{"id": "9", "name": "Greetings quiz", "module": "quiz", "section": "123", "visible": False}]
    calls = fake_gemini(monkeypatch)
    csrf = routes_content._csrf(professor_id, course_id)

    reply = client.post(f"/courses/{course_id}/content-assistant/propose",
                        data={"prompt": "What is in Week 1?", "csrf": csrf}, headers={"X-MUSAI-Fragment": "turn"})
    job = wait(settings.owner_email)

    assert calls[0] == "course_router" and "course_reader" in calls and not any(
        isinstance(call, tuple) and call[0] == "proposer" for call in calls)
    contents = next(call[2] for call in calls if isinstance(call, tuple) and call[:2] == ("tool", "course_contents"))
    assert contents["tabs"] == [{"number": 1, "name": "Week 1", "visible": True}]
    assert contents["activities"] == [{"type": "quiz", "name": "Greetings quiz", "tab": "Week 1", "visible": False}]
    result = job["result"]
    assert result["ok"] and result["route"] == "question"
    assert result["answer"]["text"] == "**Week 1** has one quiz." and result["answer"]["tools"] == ["course_contents"]
    assert result["proposal"]["actions"] == [] and writes == []
    events = [event["event"] for event in result["events"]]
    assert "request_routed" in events and "answer_finished" in events and "proposal_started" not in events
    # While it runs, the card says it is looking the answer up; done, it renders as an answer,
    # with the Markdown drawn server-side, and again as an earlier turn on the chat page.
    assert reply.headers["X-MUSAI-Turn"] == "1"
    card = client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert "data-answer-text" in card and "<strong>Week 1</strong>" in card and "Review proposal" not in card
    page = client.get(f"/courses/{course_id}/workspace/content").text
    assert "<strong>Week 1</strong>" in page
    with Session(db.engine) as sess:
        kinds = [event.kind for event in sess.query(UsageEvent).filter(UsageEvent.actor == settings.owner_email)]
    assert "assistant" in kinds and "assistant_router" in kinds


def test_an_answer_is_remembered_by_the_next_turn(pilot, router, monkeypatch):  # noqa: F811
    client, _, (professor_id, course_id, _prod), _, _ = pilot
    fake_gemini(monkeypatch, reader_tools=())
    csrf = routes_content._csrf(professor_id, course_id)
    propose = f"/courses/{course_id}/content-assistant/propose"
    client.post(propose, data={"prompt": "Who is at risk?", "csrf": csrf})
    wait(settings.owner_email)
    seen = []

    def proposer(**kwargs):
        seen.append(json.loads(kwargs["contents"]))
        return gemini.AiResult(ok=True, text=json.dumps({"message": "Ready", "actions": [{"kind": "section", "name": "abc"}]}))

    monkeypatch.setattr(routes_content.gemini, "generate", proposer)
    client.post(propose, data={"prompt": "Add a review tab for them", "csrf": csrf})
    wait(settings.owner_email)
    assert seen[0]["conversation"] == [{"outcome": "answered without changes", "professor": "Who is at risk?",
                                        "assistant": "**Week 1** has one quiz."}]
    # The answer is now an earlier turn of the thread, still drawn from its Markdown.
    assert "<strong>Week 1</strong>" in client.get(f"/courses/{course_id}/workspace/content").text


def test_a_question_that_names_a_category_skips_the_mapping_card(pilot, router, monkeypatch):  # noqa: F811
    client, _, (professor_id, course_id, _prod), _, _ = pilot
    calls = fake_gemini(monkeypatch, reader_tools=())
    prompt = "¿Qué categorías tiene el Parcial 1?"
    reply = client.post(f"/courses/{course_id}/content-assistant/propose",
                        data={"prompt": prompt, "csrf": routes_content._csrf(professor_id, course_id)},
                        follow_redirects=False)
    assert reply.status_code == 303 and "proposal=" in reply.headers["location"]  # the chat turn, not a card
    assert wait(settings.owner_email)["result"]["route"] == "question" and calls[0] == "course_router"


def test_a_plain_command_skips_the_router(pilot, router, monkeypatch):  # noqa: F811
    client, _, (professor_id, course_id, _prod), _, _ = pilot
    calls = fake_gemini(monkeypatch)
    client.post(f"/courses/{course_id}/content-assistant/propose",
                data={"prompt": "Add a tab called abc", "csrf": routes_content._csrf(professor_id, course_id)})
    job = wait(settings.owner_email)
    assert "course_router" not in calls and ("proposer", "Add a tab called abc") in calls
    assert job["result"]["proposal"]["actions"][0]["kind"] == "section"


@pytest.mark.parametrize("route", ["change", None])
def test_a_change_or_a_failed_router_goes_to_the_proposer(pilot, router, monkeypatch, route):  # noqa: F811
    client, _, (professor_id, course_id, _prod), _, _ = pilot
    calls = fake_gemini(monkeypatch, route=route)
    client.post(f"/courses/{course_id}/content-assistant/propose",
                data={"prompt": "Ponle un tema de bienvenida al curso, porfa", "csrf": routes_content._csrf(professor_id, course_id)})
    job = wait(settings.owner_email)
    assert calls[0] == "course_router" and "course_reader" not in calls
    assert job["result"]["proposal"]["actions"] and "answer" not in job["result"]


def test_the_reader_keeps_the_answer_when_the_model_falls_silent(monkeypatch):
    professor = Professor(id=1, email="professor@uach.mx")
    course = Course(id=7, professor_id=1, semester_id=None, subject="English I", level=1, group_code="1-A",
                    moodle_course_id="162")
    monkeypatch.setattr(gemini, "generate", lambda **kwargs: gemini.AiResult(
        ok=False, reason="empty", last_tool_result="{'error': 'No student matching OMAR'}", calls=1))
    result = course_reader.answer(professor=professor, course=course, prompt="How is Omar doing?", lang="en",
                                  conversation=[], files=[], load_contents=lambda: ({}, 0))
    assert result["ok"] and "No student matching OMAR" in result["answer"]["text"]
    monkeypatch.setattr(gemini, "generate", lambda **kwargs: gemini.AiResult(ok=False, reason="quota", calls=1))
    refused = course_reader.answer(professor=professor, course=course, prompt="How is Omar doing?", lang="es",
                                   conversation=[], files=[], load_contents=lambda: ({}, 0))
    assert not refused["ok"] and "cuota" in refused["error"].lower()


def test_help_topics_read_become_the_answers_sources():
    from musai.assistant.tools import tools_for

    sources = []
    tools = {tool.__name__: tool for tool in course_reader._with_sources(tools_for(None), sources)}
    tools["read_help_topic"]("getting-started")
    tools["read_help_topic"]("getting-started")
    tools["read_help_topic"]("no-such-topic")
    assert [source["id"] for source in sources] == ["getting-started"] and sources[0]["title"]


def test_course_tools_read_this_course_only():
    with Session(db.engine) as sess:
        professor = Professor(email="reader@uach.mx")
        sess.add(professor)
        sess.flush()
        semester = ensure_current_semester(sess)
        mine, other = (Course(professor_id=professor.id, semester_id=semester.id, subject="English II", level=2,
                              group_code=code, moodle_course_id=str(9100 + index)) for index, code in enumerate(("2-A", "2-B")))
        sess.add_all([mine, other])
        sess.flush()
        for course in (mine, other):
            partial = Partial(course_id=course.id, name="Parcial 2", sega_evaluacion="PARCIAL 2")
            sess.add(partial)
            sess.flush()
            due = datetime(2027, 3, 1, 12, 0) + timedelta(days=course.id)
            sess.add(ScheduledGradingRun(course_id=course.id, partial_id=partial.id, professor_id=professor.id,
                                         phase="close", due_at=due, original_deadline=due, scope={}))
        sess.commit()
        mine_id = mine.id

    def broken():
        raise RuntimeError("Moodle is down")

    tools = {tool.__name__: tool for tool in course_reader.course_tools(mine_id, broken)}
    work = tools["scheduled_work"]()
    assert len(work["grading_runs"]) == 1 and work["grading_runs"][0]["period"] == "Parcial 2"
    # The time was always empty until December 21, 2026: a text time went to a helper for datetimes.
    assert work["grading_runs"][0]["starts"].startswith("2027-")
    assert work["scheduled_work_switched_on"] is False
    assert tools["date_plan"]()["saved"] is False
    assert "error" in tools["course_contents"]()


def test_router_contract_is_small_and_defaults_to_change(monkeypatch):
    seen = {}

    def generate(**kwargs):
        seen.update(kwargs)
        return gemini.AiResult(ok=True, text="not json", calls=1)

    monkeypatch.setattr(gemini, "generate", generate)
    kind, _ = REAL_ROUTE("x" * 9000, previous={"outcome": "answered without changes"})
    assert kind == course_reader.CHANGE
    payload = json.loads(seen["contents"])
    assert len(payload["request"]) == 4000 and payload["previous_turn"]["outcome"]
    assert seen["profile"].max_remote_calls == 0 and "tools" not in seen
