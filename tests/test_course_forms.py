"""The chat without AI: each form gives the same card as the same request in words, and Gemini is never called.

The owner asked for it on December 23, 2026: the forms are always in the Actions menu, the one the words suggest opens by
itself when the AI can't be used, and the label at the top right says why.
"""
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, select

from musai import switches, use_counts
from musai.ai import budget, gemini, refusals
from musai.assistant import course_dates, course_forms, course_start, course_student_dates
from musai.config import settings
from musai.db import engine
from musai.models import AiUsage, Course
from musai.web import app as web_app
from musai.web import routes_content
from tests.test_content_assistant import pilot, wait  # noqa: F401  (fixture)
from tests.test_content_changes import chat as changes  # noqa: F401  (fixture)
from tests.test_course_dates_chat import _fake
from tests.test_course_dates_chat import chat as dates_chat  # noqa: F401  (fixture)
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)
from tests.test_messages_chat import message_chat  # noqa: F401  (fixture)
from tests.test_partials_chat import OWNER, partials  # noqa: F401  (fixture)
from tests.test_student_dates import ask as ask_student
from tests.test_student_dates import approve as approve_student
from tests.test_student_dates import asked  # noqa: F401  (fixture)
from tests.test_weights_chat import weights_chat  # noqa: F401  (fixture)

CASES = json.loads((Path(__file__).parents[1] / "devtools/router_cases.json").read_text(encoding="utf-8"))
KINDS = {"message": "message", "dates": "dates", "student_dates": "student-dates", "gradebook": "gradebook", "partials": "partial", "weights": "weights",
         "backup": "backup", "change": "visibility"}


@pytest.fixture
def no_ai(monkeypatch):
    def refuse(**kwargs):
        raise AssertionError(f"Gemini was called: {kwargs['profile'].name}")

    def off():
        monkeypatch.setattr(gemini, "generate", refuse)
        monkeypatch.setattr(routes_content.gemini, "generate", refuse)
        monkeypatch.setattr(budget, "check", lambda *args, **kwargs: (False, "credit_used_up"))

    return off


def _csrf(course_id):
    with Session(routes_content.engine) as sess:
        return routes_content._csrf(sess.get(Course, course_id).professor_id, course_id)


def send(client, course_id, action, owner=OWNER, **fields):
    sent = client.post(f"/courses/{course_id}/content-assistant/form/{action}", data={"csrf": _csrf(course_id), **fields},
                       headers={"X-MUSAI-Fragment": "turn"})
    assert sent.status_code == 200, (sent.status_code, sent.text[:300])
    return wait(owner)


def form(client, course_id, action):
    opened = client.get(f"/courses/{course_id}/content-assistant/form/{action}")
    assert opened.status_code == 200, opened.text[:300]
    return opened.text


def same(card):
    """A card without what belongs to one turn."""
    return {key: value for key, value in card.items() if key not in ("approval", "review_url", "chat_job")}


# ── the form that opens first ────────────────────────────────────────────────

def test_words_open_the_right_form_or_none():
    opened = [(kind, prompt, course_forms.suggest(prompt)) for kind, prompts in CASES.items() for prompt in prompts]
    chosen = [row for row in opened if row[2]]
    wrong = [row for row in chosen if KINDS.get(row[0]) != row[2]]
    assert len(chosen) >= 60 and len(wrong) <= 2, wrong
    for prompt, action in (("Give Ana two more days on homework 3", "student-dates"), ("move the unit 2 quiz to Friday", "dates"),
                           ("Mueve el cierre del Parcial 2 al viernes", "dates"), ("oculta la tarea 2", "visibility"),
                           ("Move Quiz 3 to Parcial 2", ""), ("show me the grades of Ana", ""), ("Send a message to my students", "message"), ("dile a Ana que ya puede entrar", "message"),
                           ("Create a quiz about the past tense", ""), ("respalda el cuestionario 2", ""), ("hola", "")):
        assert course_forms.suggest(prompt) == action, prompt


# ── the same card as in words ────────────────────────────────────────────────

def test_dates(dates_chat, monkeypatch, no_ai):  # noqa: F811
    (client, _, (professor_id, _staging, course_id), writes, _), _engine = dates_chat
    monkeypatch.setattr(course_start, "ensure_read", lambda *args, **kwargs: (False, ""))
    with Session(_engine) as sess:
        closes = course_dates._plan_for_prompt(sess, sess.get(Course, course_id))[2].windows["PARCIAL 2"].closes - timedelta(days=2)
    day = closes.strftime("%Y-%m-%d")
    _fake(monkeypatch, {"periods": [{"period": "PARCIAL 2", "closes": f"{day} 18:00"}]})
    client.post(f"/courses/{course_id}/content-assistant/propose",
                data={"prompt": f"Parcial 2 closes on {day} at 6 pm", "csrf": routes_content._csrf(professor_id, course_id)})
    words = wait(settings.owner_email)["result"]

    no_ai()
    shown = form(client, course_id, "dates")
    assert 'value="PARCIAL 2"' in shown and 'name="day"' in shown and "The whole course" in shown
    job = send(client, course_id, "dates", settings.owner_email, scope="period", period="PARCIAL 2", day=day, time="18:00")
    assert re.fullmatch(r"Partial 2 closes on .*18:00\.", job["params"]["prompt"])
    assert job["result"]["ok"] and same(job["result"]["dates"]) == same(words["dates"]) and writes == []
    assert "data-answer-review" in client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text

    slid = send(client, course_id, "dates", settings.owner_email, scope="course", days="7", direction="earlier")
    assert slid["result"]["ok"] and slid["params"]["form"]["answer"] == {"periods": [], "course_move_days": -7}


def test_one_student(asked, no_ai):  # noqa: F811
    words = ask_student(asked, {"students": ["Ana López"], "activities": ["7"], "extra_days": 2})["result"]
    no_ai()
    shown = form(asked["client"], asked["course"], "student-dates")
    ana = asked["people"][0]
    assert f'value="{ana.matricula}"' in shown and "Tarea 3" in shown and "Foro 1" not in shown
    job = send(asked["client"], asked["course"], "student-dates", student=ana.matricula, activity="7", change="extra_days", count="2")
    assert job["params"]["prompt"] == f"2 more days for {ana.full_name} in Tarea 3."
    assert job["result"]["student_dates"]["rows"] == words["student_dates"]["rows"] and asked["held"]["writes"] == []
    approve_student(asked, job)
    wait(OWNER, kind=course_student_dates.KIND)
    assert len(asked["held"]["writes"]) == 1


def test_compute(partials, no_ai):  # noqa: F811
    from tests.test_partials_chat import _ask

    client, course_id, period, _ana, answers = partials
    words = _ask(client, course_id, "Compute Partial 1", answers, {"intent": "compute", "period": str(period)})["result"]
    no_ai()
    assert "Partial 1" in form(client, course_id, "partial")
    job = send(client, course_id, "partial", period=str(period))
    assert same(job["result"]["partials"]) == same(words["partials"]) and job["params"]["prompt"] == "Compute Partial 1."


def test_weights(weights_chat, no_ai):  # noqa: F811
    from tests.test_weights_chat import _ask

    client, course_id, period, _token, answers = weights_chat
    shown = form(client, course_id, "weights")
    category = re.search(r'name="category">\s*<option value="([^"]+)"', shown)[1]
    words = _ask(client, course_id, answers, {"intent": "set", "periods": [str(period)],
                                              "changes": [{"category": category, "percent": "40"}]})["result"]
    no_ai()
    job = send(client, course_id, "weights", period=str(period), category=category, percent="40")
    assert same(job["result"]["weights"]) == same(words["weights"])


@pytest.mark.parametrize("target, kind, prompt", [("activity:33", "hide", "Hide Tarea 2."), ("section:9003", "show", "Show Drafts.")])
def test_visibility(changes, pilot, no_ai, target, kind, prompt):  # noqa: F811
    ask, approve, _card, site, *_, course_id = changes
    words = ask({"kind": kind, "target": target})["result"]
    no_ai()
    assert "Tarea 2" in form(pilot[0], course_id, "visibility")
    job = send(pilot[0], course_id, "visibility", settings.owner_email, item=target, to=kind)
    assert job["params"]["prompt"] == prompt and job["result"]["proposal"]["actions"] == words["proposal"]["actions"] and not site.calls
    approve(job)
    assert site.calls


# ── what a form refuses ──────────────────────────────────────────────────────

def test_a_form_takes_only_what_it_listed(asked, no_ai):  # noqa: F811
    no_ai()
    client, course_id, ana = asked["client"], asked["course"], asked["people"][0].matricula
    path = f"/courses/{course_id}/content-assistant/form/"
    good = {"csrf": _csrf(course_id), "student": ana, "activity": "7", "change": "extra_days", "count": "2"}
    for wrong, says in (({"student": "999"}, "Choose an option"), ({"activity": "8"}, "Choose an option"), ({"change": "remove"}, "Choose an option"),
                        ({"count": "-1"}, "whole number"), ({"count": "9999"}, "whole number"), ({"change": "closes", "day": "soon"}, "new date")):
        refused = client.post(path + "student-dates", data={**good, **wrong})
        assert refused.status_code == 422 and says in refused.text, wrong
    assert client.post(path + "student-dates", data={**good, "csrf": "x"}).status_code == 403
    assert client.get(path + "nothing").status_code == 404 and client.post(path + "nothing", data=good).status_code == 404


# ── when the AI stops ────────────────────────────────────────────────────────

def test_the_form_opens_and_the_top_right_says_why(asked, monkeypatch):  # noqa: F811
    client, course_id = asked["client"], asked["course"]
    page = f"/courses/{course_id}/workspace/content"
    assert "data-chat-action=" in client.get(page).text and "No usage available" not in client.get(page).text and "data-ai-off-badge></span>" in client.get(page).text
    monkeypatch.setattr(settings, "usage_enforce", True)
    monkeypatch.setattr(settings, "usage_monthly_micro_usd", 0)
    client.post(f"/courses/{course_id}/content-assistant/propose",
                data={"csrf": _csrf(course_id), "prompt": "Dale a Ana López dos días más en la tarea 3"})
    job = wait(OWNER, status="failed")
    result = job["result"]
    assert (result["ok"], result["ai_off"], result["form"]) == (False, "credit_used_up", "student-dates") and asked["sent"] == []
    assert use_counts.outcome("failed", result) is None and use_counts.strip(job, OWNER) is None
    shown = client.get(page + f"?proposal={job['id']}").text
    assert 'data-first="student-dates"' in shown and "You can do this without AI:" in shown and "template data-ai-off" in shown
    top = shown[shown.index("data-ai-off-badge>"):][:900]
    assert "No usage available" in top and "chip-empty" in top
    # The same request, with the form this time.
    done = send(client, course_id, "student-dates", student=asked["people"][0].matricula, activity="7", change="extra_days", count="2")
    assert done["result"]["ok"] and done["result"]["student_dates"]["rows"]


def test_looking_is_not_a_refused_request(asked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "usage_enforce", True)
    monkeypatch.setattr(settings, "usage_monthly_micro_usd", 0)
    with Session(engine) as sess:
        def blocked():
            return [row.blocked for row in sess.exec(select(AiUsage).where(AiUsage.actor == OWNER))]

        before = blocked()
        assert budget.used_up(sess, OWNER) == "credit_used_up" and blocked() == before


def test_every_reason_has_its_label():
    assert set(refusals.SHORT) == set(refusals.EXPLAINED) - {"too_big"}


def test_what_this_computer_already_knows(monkeypatch):
    monkeypatch.setattr(switches, "on", lambda name: False)
    assert gemini.known_stop() == "paused"
    monkeypatch.setattr(switches, "on", lambda name: True)
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(gemini.paths, "MODE", gemini.paths.DESKTOP)
    from musai.desktop import account

    for status, reason in (("signed_out", "signed_out"), ("pending", "not_approved"), ("outdated", "outdated"), ("offline", "offline"), ("ok", "")):
        monkeypatch.setattr(account, "status", lambda status=status: status)
        assert gemini.known_stop() == reason
    assert web_app.templates.env.globals["ai_off"]


def test_a_stop_between_the_two_calls_offers_the_form_too(asked, monkeypatch):  # noqa: F811
    def generate(**kwargs):
        if kwargs["profile"].name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": "student_dates"}), calls=1)
        return gemini.AiResult(ok=False, reason="crowded")

    monkeypatch.setattr(gemini, "generate", generate)
    asked["client"].post(f"/courses/{asked['course']}/content-assistant/propose",
                         data={"csrf": _csrf(asked["course"]), "prompt": "Dale a Ana López dos días más en la tarea 3"})
    result = wait(OWNER, status="failed")["result"]
    assert (result["ai_off"], result["form"], result["error"]) == ("crowded", "student-dates", refusals.EXPLAINED["crowded"])


# ── a message, in the professor's own words ──────────────────────────────────

def test_message(message_chat, no_ai):  # noqa: F811
    client, course_id, numbers, state = message_chat
    text = 'Lean "El Quijote"\nantes del 3 de mayo, y traigan "dudas"'
    no_ai()
    shown = form(client, course_id, "message")
    assert "Homework 2" in shown and f'value="{numbers[0]}"' in shown and 'maxlength="2000"' in shown
    job = send(client, course_id, "message", who="all", text=text, send="now")
    card = job["result"]["message"]
    assert card["text"] == text and card["mode"] == "literal" and card["when"] is None and card["approval"]
    assert [item["matricula"] for item in card["recipients"]] == sorted(numbers) and state["starts"] == []  # nothing is sent by the form
    assert job["params"]["prompt"] == f"Write to the whole group: {text}"  # as typed, never escaped

    one = send(client, course_id, "message", who="students", student=numbers[1], text="Ven a verme", send="now")
    assert [item["matricula"] for item in one["result"]["message"]["recipients"]] == [numbers[1]]
    path = f"/courses/{course_id}/content-assistant/form/message"
    for wrong, says in (({"text": " "}, "up to 2,000"), ({"text": "x" * 2001}, "up to 2,000"), ({"who": "nobody"}, "Choose an option"),
                        ({"who": "missing", "activity": "999"}, "Choose an option"), ({"send": "later"}, "new date")):
        refused = client.post(path, data={"csrf": _csrf(course_id), "who": "all", "text": "Hola", "send": "now", **wrong})
        assert refused.status_code == 422 and says in refused.text, wrong


def test_a_message_for_another_day(message_chat, monkeypatch, no_ai):  # noqa: F811
    from musai import scheduled_work

    client, course_id, _numbers, state = message_chat
    no_ai()
    monkeypatch.setattr(scheduled_work, "enabled", lambda sess: True)
    day = (datetime.now() + timedelta(days=9)).strftime("%Y-%m-%d")
    job = send(client, course_id, "message", who="missing", activity="801", text="El 1 de enero no hay clase", send="later", day=day, time="08:00")
    card = job["result"]["message"]
    assert card["when"] == {"at": f"{day}T08:00:00"} and card["activity"] == "Homework 2" and card["recipients"] == [] and not state["starts"]


def test_backup(message_chat, no_ai):  # noqa: F811
    client, course_id, *_ = message_chat
    no_ai()
    assert "data-at-once" in form(client, course_id, "backup")
    job = send(client, course_id, "backup")
    assert job["result"]["ok"] and job["result"]["route"] == "backup"
