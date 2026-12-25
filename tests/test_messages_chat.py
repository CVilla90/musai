"""Task 23 step 7A: Moodle messages through the Course Assistant chat (the owner's decisions, December 20, 2026).

Reading: "any new messages?" reads the course inbox and Gemini answers from it; nothing is marked or sent.
Sending: Gemini writes the text (or keeps the professor's words, checked here), MUS+AI picks the recipients
(everyone, named students, or who hasn't submitted an assignment, read from Moodle), Approve opens a second
step, and only "Send to N students" hands it to the Messages page's live sender.
"""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.ai import gemini
from musai.assistant import course_inbox, course_messages, course_reader
from musai.automation.messaging import MessagingRefused
from musai.db import engine
from musai.messaging import inbox, jobs as message_jobs
from musai.models import Activity, AuditLog, Course, Enrollment, Student
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE

OWNER = "professor@uach.mx"
NAMES = ("Ana Sofía López García", "Juan Pérez Ruiz", "Luis Ángel Torres Mora")


@pytest.fixture
def message_chat(my_course, sign_in, monkeypatch):
    professor_id, sample_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        sample = sess.get(Course, sample_id)
        course = Course(semester_id=sample.semester_id, professor_id=professor_id, subject="Messages",
                        group_code="MSG-TEST", level=1, moodle_course_id="582", moodle_server="virtual3")
        sess.add(course)
        sess.flush()
        numbers = []
        for index, name in enumerate(NAMES):
            student = Student(full_name=name, matricula=str(395100000 + course.id * 10 + index))
            sess.add(student)
            sess.flush()
            sess.add(Enrollment(course_id=course.id, student_id=student.id))
            numbers.append(student.matricula)
        sess.add(Activity(course_id=course.id, name="Homework 2", category="general", moodle_cmid=801,
                          moodle_modname="assign"))
        sess.add(Activity(course_id=course.id, name="Quiz 3", category="general", moodle_cmid=802,
                          moodle_modname="quiz"))
        sess.commit()
    state = {"sent": [], "starts": []}

    def generate(**kwargs):
        name = kwargs["profile"].name
        if name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": state["kind"]}), calls=1)
        state["sent"].append(json.loads(kwargs["contents"]))
        if name == "inbox_chat":
            return gemini.AiResult(ok=True, text=state["next"], calls=1)
        assert name == "message_chat"
        state["schema"] = kwargs["response_schema"]
        return gemini.AiResult(ok=True, text=json.dumps(state["next"]), calls=1)

    def start_selected(course_id, **kwargs):
        state["starts"].append((course_id, kwargs))
        return 4242

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    monkeypatch.setattr(message_jobs, "start_selected", start_selected)
    return sign_in(TestClient(app)), course.id, numbers, state


def _csrf(course_id):
    with Session(engine) as sess:
        return routes_content._csrf(sess.get(Course, course_id).professor_id, course_id)


def _ask(client, course_id, state, answer, prompt, kind="message"):
    state["kind"], state["next"] = kind, answer
    sent = client.post(f"/courses/{course_id}/content-assistant/propose",
                       data={"csrf": _csrf(course_id), "prompt": prompt})
    assert sent.status_code == 200, (sent.status_code, sent.text[:300])
    return wait(OWNER)


def _send(client, course_id, job_id, **form):
    return client.post(f"/courses/{course_id}/content-assistant/{job_id}/message/send",
                       data={"csrf": _csrf(course_id), **form}, headers={"HX-Request": "true"})


def _everyone(text="Hola, mañana no hay clase. Nos vemos el lunes."):
    return {"intent": "send", "who": "all", "mode": "written", "text": text}


# ── sending ──────────────────────────────────────────────────────────────────

def test_a_message_to_everyone_is_sent_only_after_approve_and_a_second_confirmation(message_chat):
    client, course_id, numbers, state = message_chat
    job = _ask(client, course_id, state, _everyone(), "avísales a todos que mañana no hay clase")
    result = job["result"]
    card, text = result["message"], result["answer"]["text"]
    assert result["route"] == "message" and card["approval"] and card["sent"] is None
    assert [item["matricula"] for item in card["recipients"]] == sorted(numbers) and card["everyone"]
    assert "**Message to 3 students.**" in text and "- **To**: everyone in the group" in text
    assert "> Hola, mañana no hay clase. Nos vemos el lunes." in text and "written from your request" in text
    # Gemini picks no one: it never sees the roster, only the activities and the request.
    sent = json.dumps(state["sent"][-1], ensure_ascii=False)
    assert not any(name in sent or number in sent for name, number in zip(NAMES, numbers))
    assert {item["id"] for item in state["sent"][-1]["activities"]} == {"801", "802"}

    first = _send(client, course_id, job["id"])
    assert first.status_code == 200 and "data-message-confirm" in first.text and "Send to 3 students" in first.text
    assert 'name="confirm_send" value="yes"' in first.text and state["starts"] == []
    second = _send(client, course_id, job["id"], confirm_send="yes")
    assert second.status_code == 200 and "data-message-sent" in second.text and "#message-4242" in second.text
    (target, kwargs), = state["starts"]
    assert target == course_id and kwargs["confirmed"] is True and kwargs["request_id"] == f"chat-{job['id']}"
    assert kwargs["body"] == card["text"] and kwargs["matriculas"] == sorted(numbers)
    with Session(engine) as sess:
        audit = sess.exec(select(AuditLog).where(AuditLog.action == "course_message_sent")
                          .order_by(AuditLog.id.desc())).first()
        assert not audit.dry_run and json.loads(audit.detail_json)["recipients"] == 3
    again = _send(client, course_id, job["id"], confirm_send="yes")
    assert "data-message-refused" in again.text and len(state["starts"]) == 1


def test_the_professors_words_are_kept_exactly_or_refused(message_chat):
    client, course_id, _, state = message_chat
    prompt = 'Send everyone literally: "La entrega es el viernes 5 a las 23:59, sin prórroga."'
    kept = "La entrega es el viernes 5 a las 23:59, sin prórroga."
    job = _ask(client, course_id, state, {"intent": "send", "who": "all", "mode": "literal", "text": f'"{kept}"'},
               prompt)
    assert job["result"]["message"]["text"] == kept and "your words, as typed" in job["result"]["answer"]["text"]
    # A literal text Gemini changed is refused, never sent as the professor's words.
    job = _ask(client, course_id, state, {"intent": "send", "who": "all", "mode": "literal",
                                          "text": "La entrega es el viernes 5 a las 11:59 pm."}, prompt)
    assert "message" not in job["result"] and "couldn't keep your words exactly" in job["result"]["answer"]["text"]
    mixed = {"intent": "send", "who": "all", "mode": "mixed", "kept": ["sin prórroga"],
             "text": "Hola, recuerden que la entrega es el viernes, sin prórroga."}
    assert _ask(client, course_id, state, mixed, prompt)["result"]["message"]["mode"] == "mixed"
    mixed["kept"] = ["sin excepciones"]
    assert "message" not in _ask(client, course_id, state, mixed, prompt)["result"]


def test_named_students_are_matched_here(message_chat):
    client, course_id, numbers, state = message_chat
    answer = {"intent": "send", "who": "students", "students": ["Ana López", "juan perez"], "mode": "written",
              "text": "Su calificación ya está en Moodle."}
    card = _ask(client, course_id, state, answer, "tell Ana López and Juan Pérez their grade is ready")["result"]["message"]
    assert [item["name"] for item in card["recipients"]] == list(NAMES[:2]) and not card["everyone"]
    assert "- **To**: Ana Sofía López García, Juan Pérez Ruiz" in describe_text(card)
    answer["students"] = ["Pedro"]
    job = _ask(client, course_id, state, answer, "tell Pedro his grade is ready")
    assert "No student in this group matches “Pedro”" in job["result"]["answer"]["text"]


def describe_text(card):
    return course_messages.describe(card, "en")


def _rows(monkeypatch, numbers, statuses, *, emails=True):
    rows = [{"moodle_user_id": str(900 + index), "email": f"a{number}@uach.mx" if emails else "",
             "status": status} for index, (number, status) in enumerate(zip(numbers, statuses))]
    monkeypatch.setattr(course_messages, "_read_rows", lambda professor, course, activity: rows)


def test_students_missing_an_assignment_are_read_from_moodle(message_chat, monkeypatch):
    client, course_id, numbers, state = message_chat
    _rows(monkeypatch, numbers, ["submitted", "missing", "other"])
    answer = {"intent": "send", "who": "missing", "activity": "801", "mode": "written",
              "text": "Hola, aún no veo tu Homework 2. Envíala antes del viernes."}
    job = _ask(client, course_id, state, answer, "remind the students missing homework 2 to send it by Friday")
    card = job["result"]["message"]
    assert [item["matricula"] for item in card["recipients"]] == sorted(numbers[1:]) and card["read_at"]
    assert "haven't submitted **Homework 2** in Moodle (read at" in job["result"]["answer"]["text"]
    # A list read from Moodle goes stale: after the window, the card asks for a fresh read.
    monkeypatch.setattr(course_messages, "FRESH", timedelta(seconds=-1))
    assert "data-message-refused" in _send(client, course_id, job["id"]).text and state["starts"] == []

    _rows(monkeypatch, numbers, ["submitted"] * 3)
    assert "Everyone has submitted Homework 2" in _ask(client, course_id, state, answer, "remind them")["result"]["answer"]["text"]
    _rows(monkeypatch, numbers, ["missing"] * 3, emails=False)
    assert "didn't show every student's email" in _ask(client, course_id, state, answer, "remind them")["result"]["answer"]["text"]
    # A browser failure (the portal's sign-in timing out, December 20) is a plain answer, not a crash.
    from playwright.sync_api import TimeoutError as BrowserTimeout

    def times_out(professor, course, activity):
        raise BrowserTimeout("Timeout 15000ms exceeded.")

    monkeypatch.setattr(course_messages, "_read_rows", times_out)
    assert "couldn't read Homework 2 in Moodle" in _ask(client, course_id, state, answer, "remind them")["result"]["answer"]["text"]


def test_students_without_a_finished_quiz_attempt_are_read_from_moodle(message_chat, monkeypatch):
    client, course_id, numbers, state = message_chat
    def row(index, email=True):
        return {"uid": str(700 + index), "email": f"a{numbers[index]}@uach.mx" if email else ""}

    # Moodle's report: everyone enrolled (a row per attempt; a later attempt's row has no email), then only
    # the finished attempts.
    read = {"enrolled": [row(0), row(0, email=False), row(1), row(2)], "finished": [row(0), row(0, email=False)]}
    monkeypatch.setattr(course_messages, "_read_quiz", lambda professor, course, activity: read)
    answer = {"intent": "send", "who": "missing", "activity": "802", "mode": "written",
              "text": "Hola, aún no veo tu Quiz 3 terminado."}
    card = _ask(client, course_id, state, answer, "recuérdales a los que no han hecho el Quiz 3")["result"]["message"]
    assert [item["matricula"] for item in card["recipients"]] == sorted(numbers[1:]) and card["activity"] == "Quiz 3"
    # A row without its student's email lists nobody: a gap is never "missing".
    read["enrolled"].append({"uid": "799", "email": ""})
    text = _ask(client, course_id, state, answer, "recuérdales")["result"]["answer"]["text"]
    assert "didn't show every student's email in Quiz 3" in text


def test_a_roster_change_or_an_altered_card_is_refused(message_chat):
    client, course_id, _, state = message_chat
    job = _ask(client, course_id, state, _everyone(), "avísales a todos")
    with Session(engine) as sess:
        late = Student(full_name="Late Enrollment", matricula="395199999")
        sess.add(late)
        sess.flush()
        sess.add(Enrollment(course_id=course_id, student_id=late.id))
        sess.commit()
    assert "students changed since this draft" in _send(client, course_id, job["id"], confirm_send="yes").text
    from musai import jobs

    card = {**job["result"]["message"], "text": "Something else."}
    jobs.update(job["id"], result={"message": card})
    assert "already sent or replaced" in _send(client, course_id, job["id"], confirm_send="yes").text
    assert state["starts"] == []


def test_a_refusal_from_the_sender_is_shown(message_chat, monkeypatch):
    client, course_id, _, state = message_chat
    job = _ask(client, course_id, state, _everyone(), "avísales a todos")

    def refuse(course_id, **kwargs):
        raise MessagingRefused("This message was already sent to at least one selected student.")

    monkeypatch.setattr(message_jobs, "start_selected", refuse)
    page = _send(client, course_id, job["id"], confirm_send="yes").text
    assert "data-message-refused" in page and "already sent to at least one" in page


def test_a_follow_up_edits_the_previous_draft(message_chat):
    client, course_id, _, state = message_chat
    _ask(client, course_id, state, _everyone(), "avísales a todos que mañana no hay clase")
    _ask(client, course_id, state, _everyone("Mañana no hay clase."), "hazlo más corto")
    seen = state["sent"][-1]
    assert seen["previous"]["text"] == "Hola, mañana no hay clase. Nos vemos el lunes."
    assert seen["conversation"] and "professor" in seen["conversation"][-1]


def _missing_homework(client, course_id, numbers, state, monkeypatch):
    _rows(monkeypatch, numbers, ["submitted", "missing", "other"])
    answer = {"intent": "send", "who": "missing", "activity": "801", "mode": "written",
              "text": "Hola, aún no veo tu Homework 2. Envíala antes del viernes."}
    job = _ask(client, course_id, state, answer, "remind the students missing homework 2")
    assert [item["matricula"] for item in job["result"]["message"]["recipients"]] == sorted(numbers[1:])
    assert "data-message-confirm" in _send(client, course_id, job["id"]).text
    return job


def test_moodle_is_read_again_right_before_sending(message_chat, monkeypatch):
    """Codex's reproduction (December 20, 2026): everyone submitted between the review and the click."""
    client, course_id, numbers, state = message_chat
    job = _missing_homework(client, course_id, numbers, state, monkeypatch)
    _rows(monkeypatch, numbers, ["submitted"] * 3)
    refused = _send(client, course_id, job["id"], confirm_send="yes")
    assert "data-message-refused" in refused.text and "Moodle changed since this draft" in refused.text
    # Someone newly missing is never added to the reviewed list either.
    _rows(monkeypatch, numbers, ["missing"] * 3)
    assert "Moodle changed since this draft" in _send(client, course_id, job["id"], confirm_send="yes").text

    def unreadable(professor, course, activity):
        raise RuntimeError("browser timeout")

    monkeypatch.setattr(course_messages, "_read_rows", unreadable)
    assert "read Homework 2 in Moodle" in _send(client, course_id, job["id"], confirm_send="yes").text
    assert state["starts"] == []
    # Moodle unchanged: sent to exactly the students reviewed.
    _rows(monkeypatch, numbers, ["submitted", "missing", "other"])
    assert "data-message-sent" in _send(client, course_id, job["id"], confirm_send="yes").text
    (_, kwargs), = state["starts"]
    assert kwargs["matriculas"] == sorted(numbers[1:])


def test_a_replaced_draft_cannot_be_sent_from_any_tab(message_chat):
    client, course_id, _, state = message_chat
    first = _ask(client, course_id, state, _everyone(), "avísales a todos que mañana no hay clase")
    assert "data-message-confirm" in _send(client, course_id, first["id"]).text
    second = _ask(client, course_id, state, _everyone("Mañana no hay clase."), "Make it shorter")
    assert second["result"]["route"] == "message" and second["result"]["message"]["text"] == "Mañana no hay clase."
    for form in ({}, {"confirm_send": "yes"}):
        assert "already sent or replaced" in _send(client, course_id, first["id"], **form).text
    assert state["starts"] == []
    # A question in between keeps the draft: only a new draft replaces it.
    third = _ask(client, course_id, state, {"intent": "unclear", "question": "¿A quiénes?"}, "y a los otros")
    assert "message" not in third["result"]
    assert "data-message-sent" in _send(client, course_id, second["id"], confirm_send="yes").text


def test_a_draft_replaced_during_the_moodle_re_read_is_not_sent(message_chat, monkeypatch):
    """Codex's reproduction (December 20, 2026): "Make it shorter" arrives while the send re-reads Moodle. The
    send checks the stored turn again after the read, so the replaced draft never reaches the sender."""
    client, course_id, numbers, state = message_chat
    job = _missing_homework(client, course_id, numbers, state, monkeypatch)
    rows = [{"moodle_user_id": str(900 + index), "email": f"a{number}@uach.mx", "status": status}
            for index, (number, status) in enumerate(zip(numbers, ["submitted", "missing", "other"]))]
    newer = {}

    def read_while_replaced(professor, course, activity):
        if not newer:  # the replacement's own Moodle read returns the same rows
            newer["job"] = {}
            shorter = {"intent": "send", "who": "missing", "activity": "801", "mode": "written",
                       "text": "Hola, envía tu Homework 2 antes del viernes."}
            newer["job"] = _ask(client, course_id, state, shorter, "Make it shorter")
        return rows

    monkeypatch.setattr(course_messages, "_read_rows", read_while_replaced)
    refused = _send(client, course_id, job["id"], confirm_send="yes")
    assert "already sent or replaced" in refused.text and state["starts"] == []
    # The refusal links the draft that replaced it.
    assert "data-message-replaced" in refused.text and f"proposal={newer['job']['id']}" in refused.text
    stored = routes_content._job(OWNER, course_id, job["id"])["result"]["message"]
    assert stored["replaced"] == newer["job"]["id"] and not stored["sent"]
    assert "data-message-sent" in _send(client, course_id, newer["job"]["id"], confirm_send="yes").text
    (_, kwargs), = state["starts"]
    assert kwargs["body"] == "Hola, envía tu Homework 2 antes del viernes."


def test_a_draft_replaced_while_moodle_changed_still_links_the_newer_one(message_chat, monkeypatch):
    """Codex's reproduction (December 21, 2026): the edit and the pending send both see Moodle changed, so the
    re-read refuses before `dispatch`. The refusal still shows the stored card, with its link."""
    client, course_id, numbers, state = message_chat
    job = _missing_homework(client, course_id, numbers, state, monkeypatch)
    rows = [{"moodle_user_id": str(900 + index), "email": f"a{number}@uach.mx", "status": status}
            for index, (number, status) in enumerate(zip(numbers, ["submitted", "submitted", "missing"]))]
    newer = {}

    def read_while_replaced(professor, course, activity):
        if not newer:
            newer["job"] = {}
            shorter = {"intent": "send", "who": "missing", "activity": "801", "mode": "written",
                       "text": "Hola, envía tu Homework 2 antes del viernes."}
            newer["job"] = _ask(client, course_id, state, shorter, "Make it shorter")
        return rows

    monkeypatch.setattr(course_messages, "_read_rows", read_while_replaced)
    refused = _send(client, course_id, job["id"], confirm_send="yes")
    assert len(newer["job"]["result"]["message"]["recipients"]) == 1 and state["starts"] == []
    assert "data-message-replaced" in refused.text and f"proposal={newer['job']['id']}" in refused.text
    # Moodle changed with no replacement: the changed-list warning, as before.
    _rows(monkeypatch, numbers, ["submitted"] * 3)
    moved = _send(client, course_id, newer["job"]["id"], confirm_send="yes")
    assert "Moodle changed since this draft" in moved.text and "data-message-replaced" not in moved.text


def test_replacing_a_draft_waits_while_one_is_being_handed_to_the_sender(message_chat):
    """Replacement and dispatch are exclusive: the sender is called under the lock `_retire` takes."""
    import threading

    client, course_id, _, state = message_chat
    first = _ask(client, course_id, state, _everyone(), "avísales a todos que mañana no hay clase")
    held = []

    def start_selected(course_id, **kwargs):
        held.append(course_messages._DISPATCH.locked())
        state["starts"].append((course_id, kwargs))
        return 4242

    message_jobs.start_selected, original = start_selected, message_jobs.start_selected
    try:
        assert "data-message-sent" in _send(client, course_id, first["id"], confirm_send="yes").text
    finally:
        message_jobs.start_selected = original
    assert held == [True]
    # A retire started while the lock is held waits for it, then leaves the sent draft as sent.
    with course_messages._DISPATCH:
        retire = threading.Thread(target=course_messages._retire, args=(OWNER, course_id, first["id"] + 1))
        retire.start()
        retire.join(0.2)
        assert retire.is_alive()
    retire.join(2)
    assert not retire.is_alive()
    stored = routes_content._job(OWNER, course_id, first["id"])["result"]["message"]
    assert stored["sent"] == 4242 and not stored.get("replaced")


def test_a_new_conversation_leaves_the_previous_draft_alone(message_chat):
    """Codex's reproduction (December 20, 2026): a new conversation neither edits nor retires the last draft."""
    client, course_id, numbers, state = message_chat
    first = _ask(client, course_id, state, _everyone(), "avísales a todos que mañana no hay clase")
    state["kind"], state["next"] = "message", _everyone("Hola, el examen es el viernes.")
    posted = client.post(f"/courses/{course_id}/content-assistant/propose",
                         data={"csrf": _csrf(course_id), "prompt": "avísales a todos que el examen es el viernes",
                               "new_conversation": "yes"})
    assert posted.status_code == 200
    second = wait(OWNER)
    assert second["params"].get("new_conversation") and second["result"]["message"]["text"] == "Hola, el examen es el viernes."
    assert state["sent"][-1]["previous"] is None
    stored = routes_content._job(OWNER, course_id, first["id"])["result"]["message"]
    assert not stored.get("replaced")
    # Both drafts stand on their own: each is sent only from its own card.
    assert "data-message-sent" in _send(client, course_id, first["id"], confirm_send="yes").text
    assert state["starts"][-1][1]["body"] == "Hola, mañana no hay clase. Nos vemos el lunes."


def test_a_short_follow_up_to_a_draft_reaches_the_router(message_chat):
    client, course_id, _, state = message_chat
    assert not course_reader.needs_router("Make it shorter")
    _ask(client, course_id, state, _everyone(), "avísales a todos que mañana no hay clase")
    job = _ask(client, course_id, state, _everyone("Mañana no hay clase."), "Make it shorter")
    assert job["result"]["route"] == "message"
    assert state["sent"][-1]["previous"]["text"] == "Hola, mañana no hay clase. Nos vemos el lunes."


def test_the_two_steps_work_without_javascript(message_chat):
    client, course_id, numbers, state = message_chat
    job = _ask(client, course_id, state, _everyone(), "avísales a todos que mañana no hay clase")
    url = f"/courses/{course_id}/content-assistant/{job['id']}/message/send"
    first = client.post(url, data={"csrf": _csrf(course_id)}, follow_redirects=False)
    assert first.status_code == 200 and "data-message-confirm" in first.text and "<html" in first.text
    assert state["starts"] == [] and "Back to the Course Assistant" in first.text
    second = client.post(url, data={"csrf": _csrf(course_id), "confirm_send": "yes"}, follow_redirects=False)
    assert second.status_code == 200 and "data-message-sent" in second.text and len(state["starts"]) == 1
    again = client.post(url, data={"csrf": _csrf(course_id), "confirm_send": "yes"}, follow_redirects=False)
    assert again.status_code == 200 and "data-message-refused" in again.text and len(state["starts"]) == 1


# ── reading ──────────────────────────────────────────────────────────────────

def test_the_inbox_is_read_and_answered_without_marking_or_sending(message_chat, monkeypatch):
    client, course_id, _, state = message_chat
    messages = [{"name": NAMES[0], "groups": ["MSG-TEST · Messages"], "text": "Profe, ¿ya está mi calificación?",
                 "timestamp": "2026-12-20T18:00:00+00:00", "local_time": "20/12/2026 12:00"}]
    monkeypatch.setattr(inbox, "read_course_inbox", lambda professor_id, course_id: {"messages": messages,
                                                                                   "scanned": 7})
    job = _ask(client, course_id, state, "Ana Sofía López García pregunta si ya está su calificación.",
               "¿qué me preguntan los alumnos?", kind="inbox")
    result = job["result"]
    assert result["route"] == "inbox" and "Ana Sofía López García pregunta" in result["answer"]["text"]
    assert "Nothing was marked as read." in result["answer"]["text"] and result["answer"]["review_url"].endswith("/mensajes")
    assert state["sent"][-1]["messages"] == [{"from": NAMES[0], "sent": "20/12/2026 12:00",
                                             "text": "Profe, ¿ya está mi calificación?"}]
    assert state["starts"] == []
    # A follow-up sees the last turn as the chat memory keeps it (Codex's review, December 20, 2026).
    _ask(client, course_id, state, "Solo eso.", "¿qué más dijo?", kind="inbox")
    last = state["sent"][-1]["conversation"][-1]
    assert last["professor"] == "¿qué me preguntan los alumnos?" and "Ana Sofía López García pregunta" in last["assistant"]

    calls = len(state["sent"])
    monkeypatch.setattr(inbox, "read_course_inbox", lambda professor_id, course_id: {"messages": [], "scanned": 12})
    job = _ask(client, course_id, state, "", "any new messages?", kind="inbox")
    assert "among your latest 12 Moodle messages" in job["result"]["answer"]["text"] and len(state["sent"]) == calls

    def refused(professor_id, course_id):
        raise MessagingRefused(inbox.UNAVAILABLE)

    monkeypatch.setattr(inbox, "read_course_inbox", refused)
    job = _ask(client, course_id, state, "", "any new messages?", kind="inbox")
    assert "Could not load the Moodle inbox" in job["result"]["answer"]["text"]


@pytest.mark.parametrize("prompt", ["Send everyone a reminder about Friday", "create a message for Ana",
                                    "make a reminder for the group", "envía un aviso a todos"])
def test_message_requests_reach_the_router(prompt):
    assert course_reader.needs_router(prompt)
