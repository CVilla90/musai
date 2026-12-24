"""Messages to students approved in the chat and sent later (the owner's idea, December 23, 2026)."""
import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai import jobs, scheduled_work
from musai.ai import gemini
from musai.assistant import course_messages, course_reader
from musai.automation.messaging import MessagingRefused
from musai.coursedates import current, editor, store
from musai.db import engine
from musai.desktop import scheduler as desk, win
from musai.messaging import jobs as sender, scheduled
from musai.models import AuditLog, Course, Enrollment, JobRequest, Professor, ScheduledMessage, Student
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content, routes_dates, routes_work
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE
from tests.test_dates_editor import _course

OWNER = "professor@uach.mx"
HTMX = {"HX-Request": "true"}
PERIOD = "PARCIAL 1"
DAY = timedelta(days=1)


def _now():
    return scheduled._local(datetime.utcnow()).replace(second=0, microsecond=0)


@pytest.fixture
def world(my_course, sign_in, monkeypatch):
    """A course whose Partial 1 opens in ten days and closes in thirty, with three students."""
    client, professor, course, essay = _course(my_course, sign_in)
    opens = (_now() + 10 * DAY).replace(hour=0, minute=0)
    with Session(engine, expire_on_commit=False) as sess:
        for row in sess.exec(select(ScheduledMessage)):
            sess.delete(row)
        terms, _ = editor.definitions(sess, course)
        plan = editor.suggested(opens.date(), None, "semester", 0, editor.LatePolicy(), terms)
        window = plan.windows[PERIOD].model_copy(update={"opens": opens, "closes": opens + 20 * DAY - timedelta(minutes=1)})
        plan = editor.Schedule.model_validate(plan.model_copy(update={"windows": plan.windows | {PERIOD: window}}).model_dump())
        store.save_settings(sess, course.id, date_editor=plan.model_dump(mode="json"))
        numbers = []
        for index, name in enumerate(("Ana López", "Juan Pérez", "Luis Torres")):
            student = Student(full_name=name, matricula=str(396100000 + course.id * 10 + index))
            sess.add(student)
            sess.flush()
            sess.add(Enrollment(course_id=course.id, student_id=student.id))
            numbers.append(student.matricula)
        sess.commit()

    class World:
        starts, asked, open_now, edits = [], [], {"11": True, "12": True}, {"periods": []}

    World.client, World.professor, World.course, World.numbers, World.opens = client, professor, course, numbers, opens
    World.kind, World.answer = "message", {}

    def generate(**kwargs):
        name = kwargs["profile"].name
        World.asked.append((name, kwargs))
        text = {"course_router": {"kind": World.kind}, "message_chat": World.answer, "course_dates": World.edits}[name]
        return gemini.AiResult(ok=True, text=json.dumps(text), calls=1)

    def start_selected(course_id, **kwargs):
        with Session(engine) as sess:
            job = JobRequest(kind=sender.COURSE_SEND, requested_by=OWNER, status="done", params_json=json.dumps(
                {"course_id": course_id, "recipients": [{"matricula": n} for n in kwargs["matriculas"]]}))
            sess.add(job)
            sess.commit()
            World.starts.append(kwargs)
            return job.id

    from musai.assistant import course_start

    monkeypatch.setattr(course_start, "ensure_read", lambda *args, **kwargs: (False, ""))
    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    monkeypatch.setattr(sender, "start_selected", start_selected)
    monkeypatch.setattr(scheduled_work, "enabled", lambda sess=None: True)
    monkeypatch.setattr(scheduled, "_open_now", lambda professor, course, wanted: {
        cmid: World.open_now[cmid] for cmid in wanted if cmid in World.open_now})
    yield World
    with Session(engine) as sess:
        for row in sess.exec(select(ScheduledMessage)):
            sess.delete(row)
        sess.commit()


def _csrf(world):
    return routes_content._csrf(world.professor.id, world.course.id)


def _ask(world, prompt, **answer):
    if answer:
        world.answer = {"intent": "send", "who": "all", "mode": "written", "text": "Hola: ya está abierto el parcial.",
                        "sends": "later" if answer.get("when") else "as_before", **answer}
    sent = world.client.post(f"/courses/{world.course.id}/content-assistant/propose",
                             data={"csrf": _csrf(world), "prompt": prompt})
    assert sent.status_code == 303, sent.text[:300]
    return wait(OWNER)


def _confirm(world, job, **form):
    return world.client.post(f"/courses/{world.course.id}/content-assistant/{job['id']}/message/send",
                             data={"csrf": _csrf(world), "confirm_send": "yes", **form}, headers=HTMX)


def _row(**values):
    """The newest message, after changing `values` in it."""
    with Session(engine, expire_on_commit=False) as sess:
        row = sess.exec(select(ScheduledMessage).order_by(ScheduledMessage.id.desc())).first()
        for name, value in values.items():
            setattr(row, name, value)
        sess.add(row)
        sess.commit()
        sess.refresh(row)
        return row


def _due(ago=timedelta(minutes=1)):
    past = datetime.utcnow() - ago
    return _row(due_at=past, check_at=past)


def _open_window(world):
    """The plan's Partial 1 is open now."""
    with Session(engine) as sess:
        course = sess.get(Course, world.course.id)
        terms, _ = editor.definitions(sess, course)
        plan = editor.load(sess, course, terms)
        opens = _now() - DAY
        plan.windows[PERIOD] = plan.windows[PERIOD].model_copy(update={"opens": opens})
        store.save_settings(sess, course.id, date_editor=plan.model_copy(update={"starts": opens.date()}).model_dump(mode="json"))
        row = sess.exec(select(ScheduledMessage)).one()
        if row.scope["when"].get("of"):
            row.scope = {**row.scope, "when": {**row.scope["when"], "event": opens.isoformat()}}
            sess.add(row)
            sess.commit()


# ── when ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("event, when, sent", [
    ("2027-01-25T00:00", {}, "2027-01-25T08:00"),                              # not at midnight
    ("2027-01-25T10:00", {}, "2027-01-25T10:05"),                              # right after it opens
    ("2027-01-25T22:30", {}, "2027-01-26T08:00"),
    ("2027-02-10T23:59", {"days": -1}, "2027-02-09T20:00"),                    # before a close, earlier and not later
    ("2027-02-10T23:59", {"days": -1, "time": "10:30"}, "2027-02-09T10:30"),   # an hour asked for is kept
    ("2027-02-10T23:59", {"hours": -2}, "2027-02-10T21:59"),
])
def test_a_message_goes_out_by_day_unless_an_hour_was_asked(event, when, sent):
    assert scheduled.moment(datetime.fromisoformat(event), when) == datetime.fromisoformat(sent)


NOON = datetime(2026, 12, 23, 12, 0)  # a Wednesday


@pytest.mark.parametrize("read, prompt, sent", [
    ("2027-01-25 08:00", "On January 25 at 8 remind everyone", "2027-01-25T08:00"),
    ("2026-01-25 08:00", "El 25 de enero a las 8 avísales", "2027-01-25T08:00"),   # the January already gone
    ("2026-12-28", "El lunes avísales a todos", "2026-12-28T08:00"),               # a day without an hour
    ("2026-12-24 09:00", "Mañana a las 9 avísales que el examen es el 15 de enero", "2026-12-24T09:00"),
    ("2026-12-28 09:00", "El lunes a las 9 avísales que el examen es el viernes", "2026-12-28T09:00"),
])
def test_the_day_is_checked_against_the_request(read, prompt, sent):
    assert course_messages._named_day(read, prompt, NOON) == datetime.fromisoformat(sent)


@pytest.mark.parametrize("read, prompt", [
    ("2027-02-25 08:00", "On January 25 at 8 remind everyone"),
    ("2026-12-29 08:00", "El lunes a las 8 avísales"),
    ("next monday", "El lunes a las 8 avísales"),
    ("2026-12-23", "Hoy avísales"),  # today, and the usual hour has passed
])
def test_a_day_in_doubt_is_asked_again(read, prompt):
    with pytest.raises(course_messages.Question):
        course_messages._named_day(read, prompt, NOON)


# ── the card ──────────────────────────────────────────────────────────────────

def test_a_message_for_monday_is_scheduled_and_never_sent_now(world):
    """The bug that started this: "On Monday at 8, tell everyone…" gave a card without the day, and confirming
    sent it at once."""
    at = (_now() + 3 * DAY).replace(hour=8, minute=0)
    job = _ask(world, "In 3 days at 8 tell everyone Partial 1 is about to open", when={"at": f"{at:%Y-%m-%d %H:%M}"})
    card = job["result"]["message"]
    assert card["when"] == {"at": at.isoformat()} and len(card["recipients"]) == 3
    page = world.client.get(f"/courses/{world.course.id}/content-assistant/{job['id']}").text
    assert "Schedule it" in page and "Send to 3 students" not in page and "data-message-apply" not in page
    assert f"{at:%H:%M}" in page and world.starts == []

    done = _confirm(world, job)
    assert done.status_code == 200 and "on the schedule" in done.text and world.starts == []
    row = _row()
    assert (row.state, scheduled._local(row.due_at)) == ("scheduled", at)
    assert "data-message-refused" in _confirm(world, job).text  # the same card again, from another tab
    with Session(engine) as sess:
        assert len(sess.exec(select(ScheduledMessage)).all()) == 1
    scheduled.settle()
    assert scheduled.due() == [] and world.starts == []

    listed = world.client.get(f"/courses/{world.course.id}/scheduled").text
    assert "Message to students" in listed and "Hola: ya está abierto el parcial." in listed and "To everyone in the group" in listed
    history = world.client.get(f"/courses/{world.course.id}/history").text
    assert "Scheduled the message" in history


def test_it_is_canceled_from_the_scheduled_tab(world):
    _confirm(world, _ask(world, "In 3 days tell them", when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"}))
    form = {"task": f"message-{_row().id}", "csrf": routes_work._csrf(world.professor.id, world.course.id), "confirmed": "yes"}
    url = f"/courses/{world.course.id}/scheduled/remove"
    assert "removed=" in world.client.post(url, data=form).headers["location"]
    assert _due().state == "cancelled" and scheduled.due() == []
    assert "error=" in world.client.post(url, data=form).headers["location"]


def test_with_scheduled_work_off_it_says_so(world, monkeypatch):
    monkeypatch.setattr(scheduled_work, "enabled", lambda sess=None: False)
    job = _ask(world, "In 3 days tell them", when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"})
    assert "message" not in job["result"] and "scheduled work is off" in job["result"]["answer"]["text"]


def test_a_message_tied_to_an_opening_waits_for_it(world):
    job = _ask(world, "When Partial 1 opens, tell everyone", when={"of": PERIOD, "edge": "opens"})
    card = job["result"]["message"]
    assert card["opened"] == PERIOD and card["when"]["at"] == world.opens.replace(hour=8).isoformat()
    context = json.loads([kwargs for name, kwargs in world.asked if name == "message_chat"][-1]["contents"])
    assert {"id": PERIOD, "name": "Partial 1"}.items() <= context["dates"][0].items()
    page = world.client.get(f"/courses/{world.course.id}/content-assistant/{job['id']}").text
    assert "checks in Moodle that Partial 1 is open" in page


def test_saying_open_before_it_opens_is_refused(world):
    job = _ask(world, "In 3 days tell them it's open", when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"}, opened=PERIOD)
    assert "message" not in job["result"] and "after the time you said" in job["result"]["answer"]["text"]


@pytest.mark.parametrize("prompt", ["On Monday at 8 tell everyone", "Change the scheduled one to 10"])
def test_a_moment_that_was_not_read_is_asked_and_never_becomes_now(world, prompt):
    """Measured live, December 23, 2026: "el lunes a las 8 mándales…" came back without its day."""
    first = _ask(world, "In 3 days tell them", when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"})
    if "scheduled" in prompt:
        _confirm(world, first)
    job = _ask(world, prompt, sends="later", **({"replaces": str(_row().id)} if "scheduled" in prompt else {}))
    assert "message" not in job["result"] and "not sure when to send it" in job["result"]["answer"]["text"]


def test_an_altered_card_or_a_passed_time_is_refused(world):
    job = _ask(world, "In 3 days tell them", when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"})
    card = job["result"]["message"]
    jobs.update(job["id"], result={"message": {**card, "when": {"at": (_now() + 4 * DAY).isoformat()}}})
    assert "data-message-refused" in _confirm(world, job).text
    past = {**card, "when": {"at": (_now() - DAY).isoformat()}}
    past["approval"] = course_messages._seal(world.course.id, world.professor.id, job["id"], past)
    jobs.update(job["id"], result={"message": past})
    assert "already passed" in _confirm(world, job).text
    with Session(engine) as sess:
        assert sess.exec(select(ScheduledMessage)).all() == []


def test_changing_a_scheduled_message_keeps_its_day_and_replaces_it(world):
    at = (_now() + 3 * DAY).replace(hour=9, minute=30)
    _confirm(world, _ask(world, "In 3 days at 9:30 tell them", when={"at": f"{at:%Y-%m-%d %H:%M}"}))
    first = _row().id
    # Gemini says which one it changes and leaves the day out: it must not turn into a message sent now.
    job = _ask(world, "Make the scheduled one shorter", text="Hola: ya abrió.", replaces=str(first))
    assert job["result"]["message"]["when"] == {"at": at.isoformat()} and job["result"]["message"]["replaces"] == first
    _confirm(world, job)
    with Session(engine) as sess:
        assert [(row.state, row.scope["text"]) for row in sess.exec(select(ScheduledMessage).order_by(ScheduledMessage.id))] == [
            ("cancelled", "Hola: ya está abierto el parcial."), ("scheduled", "Hola: ya abrió.")]


def test_a_follow_up_to_a_draft_for_later_stays_for_later(world):
    at = (_now() + 3 * DAY).replace(hour=9, minute=30)
    _ask(world, "In 3 days at 9:30 tell them", when={"at": f"{at:%Y-%m-%d %H:%M}"})
    assert _ask(world, "Make it shorter", text="Hola.")["result"]["message"]["when"] == {"at": at.isoformat()}
    assert _ask(world, "Send it now instead", text="Hola.", sends="now")["result"]["message"]["when"] is None


# ── its day ───────────────────────────────────────────────────────────────────

def _opening(world):
    _confirm(world, _ask(world, "When Partial 1 opens, tell everyone", when={"of": PERIOD, "edge": "opens"}))
    _open_window(world)
    return _due()


def test_it_is_sent_once_when_moodle_shows_it_open(world):
    row = _opening(world)
    scheduled.settle()
    assert scheduled.due() == [row.id]
    scheduled.send(row.id)
    scheduled.send(row.id)
    assert [(kwargs["matriculas"], kwargs["request_id"]) for kwargs in world.starts] == [
        (sorted(world.numbers), f"scheduled-{row.id}")]
    assert _row().state == "sending"
    scheduled.settle()
    assert _row().state == "sent" and scheduled.due() == []
    assert "task-list" not in world.client.get(f"/courses/{world.course.id}/scheduled").text


@pytest.mark.parametrize("moodle, words", [({"11": False, "12": True}, "Short essay"), ({}, "any activity of Partial 1")])
def test_it_is_not_sent_when_moodle_does_not_show_it_open(world, moodle, words):
    row = _opening(world)
    world.open_now = moodle
    scheduled.send(row.id)
    row = _row()
    assert world.starts == [] and row.state == "needs_review" and words in row.note
    page = world.client.get(f"/courses/{world.course.id}/scheduled").text
    assert words in page and "Take it off the list" in page


def test_moodle_down_means_later_and_never_sent_blind(world, monkeypatch):
    row = _opening(world)
    monkeypatch.setattr(scheduled, "_open_now", lambda *args: (_ for _ in ()).throw(OSError("down")))
    scheduled.send(row.id)
    after = _row()
    assert world.starts == [] and after.state == "scheduled" and after.check_at > datetime.utcnow() + timedelta(minutes=20)


def test_it_waits_while_the_dates_are_changing(world, monkeypatch):
    row = _opening(world)
    monkeypatch.setattr(jobs, "running_for", lambda *args, **kwargs: {"id": 1})
    scheduled.send(row.id)
    assert world.starts == [] and _row().state == "scheduled"


def test_the_students_missing_it_are_read_on_the_day(world, monkeypatch):
    monkeypatch.setattr(course_messages, "missing_students", lambda *args: pytest.fail("read too early"))
    at = f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"
    job = _ask(world, "In 3 days remind whoever is missing the essay", who="missing", activity="11", when={"at": at})
    page = world.client.get(f"/courses/{world.course.id}/content-assistant/{job['id']}").text
    assert job["result"]["message"]["recipients"] == [] and "at that time" in page
    _confirm(world, job)
    row = _due()
    monkeypatch.setattr(course_messages, "missing_students", lambda *args: [world.numbers[1]])
    scheduled.send(row.id)
    assert world.starts[0]["matriculas"] == [world.numbers[1]]


def test_nobody_missing_it_means_no_message(world, monkeypatch):
    _confirm(world, _ask(world, "In 3 days remind whoever is missing the essay", who="missing", activity="11",
                         when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"}))
    monkeypatch.setattr(course_messages, "missing_students", lambda *args: [])
    scheduled.send(_due().id)
    assert world.starts == [] and _row().state == "skipped"


def test_a_student_who_left_or_a_refusal_stops_it(world, monkeypatch):
    at = f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"
    _confirm(world, _ask(world, "In 3 days tell Ana", who="students", students=["Ana"], when={"at": at}))
    with Session(engine) as sess:
        gone = sess.exec(select(Enrollment).join(Student).where(Student.matricula == world.numbers[0])).one()
        sess.delete(gone)
        sess.commit()
    scheduled.send(_due().id)
    assert world.starts == [] and _row().note == scheduled.LEFT

    _confirm(world, _ask(world, "In 3 days tell them all", when={"at": at}))
    monkeypatch.setattr(sender, "start_selected", lambda *args, **kwargs: (_ for _ in ()).throw(MessagingRefused("No.")))
    scheduled.send(_due().id)
    assert (_row().state, _row().note) == ("needs_review", "No.")


def test_a_send_cut_off_is_never_repeated(world):
    row = _opening(world)
    scheduled.send(row.id)
    with Session(engine) as sess:
        job = sess.get(JobRequest, _row().job_id)
        job.status, job.created_at = "running", datetime.utcnow() - DAY
        sess.add(job)
        sess.commit()
    scheduled.settle()
    assert (_row().state, _row().note) == ("needs_review", scheduled.CUT_OFF) and scheduled.due() == []


def test_a_group_that_changed_is_read_again_once(world, monkeypatch):
    row = _opening(world)
    refreshed = []

    def update_gradebook(job_id, professor_id, course_id):
        refreshed.append(course_id)
        with Session(engine) as sess:
            new = Student(full_name="New Student", matricula=str(396900000 + course_id))
            sess.add(new)
            sess.flush()
            sess.add(Enrollment(course_id=course_id, student_id=new.id))
            sess.commit()
        return {"ok": True}

    def refused(**result):
        with Session(engine) as sess:
            job = sess.get(JobRequest, _row().job_id)
            job.status, job.result_json = "failed", json.dumps({"error": "En Moodle hay 1 estudiante(s) que MUS+AI no conoce", **result})
            sess.add(job)
            sess.commit()
        scheduled.settle()

    from musai.web import routes_course
    monkeypatch.setattr(routes_course, "_gradebook_work", update_gradebook)
    scheduled.send(row.id)
    refused(roster_stale=True)
    assert _row().state == "scheduled" and scheduled.due() == [row.id] and refreshed == []
    scheduled.send(row.id)
    assert refreshed == [world.course.id] and [len(kwargs["matriculas"]) for kwargs in world.starts] == [3, 4]
    assert world.starts[0]["request_id"] != world.starts[1]["request_id"]
    refused(roster_stale=True)  # still not the same: the professor decides
    assert _row().state == "needs_review" and "no conoce" in _row().note and scheduled.due() == []


def test_a_send_moodle_never_confirmed_is_not_tried_again(world):
    row = _opening(world)
    scheduled.send(row.id)
    with Session(engine) as sess:
        job = sess.get(JobRequest, _row().job_id)
        job.status, job.result_json = "failed", json.dumps({"error": "Moodle could not complete the request.", "delivery_unknown": True})
        sess.add(job)
        sess.commit()
    scheduled.settle()
    assert _row().state == "needs_review" and scheduled.due() == []


# ── when the dates change ─────────────────────────────────────────────────────

def _move(world, days):
    with Session(engine) as sess:
        course = sess.get(Course, world.course.id)
        terms, _ = editor.definitions(sess, course)
        plan = editor.load(sess, course, terms)
        plan.windows[PERIOD] = plan.windows[PERIOD].model_copy(update={"opens": world.opens + days * DAY})
        store.save_settings(sess, course.id, date_editor=plan.model_dump(mode="json"))


def test_the_message_moves_with_the_opening(world):
    _confirm(world, _ask(world, "When Partial 1 opens, tell everyone", when={"of": PERIOD, "edge": "opens"}))
    _move(world, 2)
    scheduled.settle()
    row = _row()
    assert row.state == "scheduled" and scheduled._local(row.due_at) == (world.opens + 2 * DAY).replace(hour=8)
    scheduled.settle()
    with Session(engine) as sess:
        assert len(sess.exec(select(AuditLog).where(AuditLog.action == "work_scheduled",
                                                    AuditLog.target == f"course:{world.course.id}")).all()) == 2


@pytest.mark.parametrize("text", ["Hola: hoy, lunes, abre el parcial.", "Hi, it closes on January 30.", "Cierra a las 23:59."])
def test_a_text_that_names_a_day_stops_instead(world, text):
    _confirm(world, _ask(world, "When Partial 1 opens, tell everyone", when={"of": PERIOD, "edge": "opens"}, text=text))
    _move(world, 2)
    scheduled.settle()
    assert (_row().state, _row().note) == ("needs_review", scheduled.DATES_MOVED)


# ── together with a date change ───────────────────────────────────────────────

def _together(world, monkeypatch, **answer):
    """"Open Partial 1 in twelve days, and then remind everyone": one card, confirmed once."""
    with Session(engine) as sess:
        store.save_settings(sess, world.course.id, moodle_dates={
            "read_at": datetime.utcnow().isoformat(), "idc": "117", "host": "virtual3.uach.mx", "activities": {}})
    monkeypatch.setattr(current, "is_fresh", lambda *args, **kwargs: True)
    opens = world.opens + 2 * DAY
    world.kind = "dates"
    world.edits = {"periods": [{"period": PERIOD, "opens": f"{opens:%Y-%m-%d %H:%M}"}], "tell_students": True}
    job = _ask(world, f"Open Partial 1 on {opens:%Y-%m-%d} and then remind everyone that it's open", **answer)
    launched = []
    monkeypatch.setattr(routes_dates.jobs, "launch", lambda job_id, *args, **kwargs: launched.append(job_id))
    return job, opens, launched


def _finish(job_id, **result):
    with Session(engine) as sess:
        job = sess.get(JobRequest, job_id)
        job.status, job.finished_at, job.result_json = "done", datetime.utcnow(), json.dumps(result)
        sess.add(job)
        sess.commit()


def test_a_date_change_and_its_message_are_one_card_and_one_confirmation(world, monkeypatch):
    job, opens, launched = _together(world, monkeypatch, when={"of": PERIOD, "edge": "opens"})
    message = job["result"]["dates"]["message"]
    assert message["when"]["at"] == opens.replace(hour=8).isoformat() and message["opened"] == PERIOD
    url = f"/courses/{world.course.id}/content-assistant/{job['id']}"
    page = world.client.get(url).text
    assert "Confirm the dates and the message" in page and "Then, a message to your students" in page
    assert "Hola: ya está abierto el parcial." in page

    done = world.client.post(f"{url}/dates/apply", data={"csrf": _csrf(world)}, headers=HTMX)
    assert 'id="dates-progress"' in done.text and len(launched) == 1
    row = _row()
    assert (row.state, row.job_id) == ("waiting", launched[0])
    monkeypatch.setattr(jobs, "is_alive", lambda job_id: True)
    scheduled.settle()
    assert _row().state == "waiting"  # Moodle doesn't have the dates yet
    _finish(launched[0], ok=True)
    scheduled.settle()
    assert _row().state == "scheduled" and world.starts == []
    assert "See what is scheduled" in world.client.get(url).text


def test_without_the_new_dates_in_moodle_nothing_is_sent(world, monkeypatch):
    job, _opens, launched = _together(world, monkeypatch, when={"of": PERIOD, "edge": "opens"})
    world.client.post(f"/courses/{world.course.id}/content-assistant/{job['id']}/dates/apply",
                      data={"csrf": _csrf(world)}, headers=HTMX)
    _finish(launched[0], ok=False, total=2, failures=[{"cmid": "11"}, {"cmid": "12"}])
    scheduled.settle()
    assert (_row().state, _row().note) == ("needs_review", scheduled.DATES_FAILED)


def test_a_message_about_the_change_itself_goes_right_after_it(world, monkeypatch):
    job, _opens, launched = _together(world, monkeypatch, text="Hola: cambió la fecha del parcial.")
    assert job["result"]["dates"]["message"]["when"]["after_dates"]
    assert "Right after the new dates are in Moodle" in world.client.get(
        f"/courses/{world.course.id}/content-assistant/{job['id']}").text
    world.client.post(f"/courses/{world.course.id}/content-assistant/{job['id']}/dates/apply",
                      data={"csrf": _csrf(world)}, headers=HTMX)
    assert scheduled.due() == []
    _finish(launched[0], ok=True)
    scheduled.settle()
    scheduled.send(_row().id)
    assert len(world.starts) == 1


def test_a_message_that_cannot_be_written_never_blocks_the_dates(world, monkeypatch):
    job, *_ = _together(world, monkeypatch, who="students", students=["Nobody Here"])
    assert "message" not in job["result"]["dates"] and job["result"]["dates"]["approval"]
    assert "The message isn't ready" in job["result"]["answer"]["text"]


def test_a_changed_group_refuses_the_whole_card(world, monkeypatch):
    job, _opens, launched = _together(world, monkeypatch, when={"of": PERIOD, "edge": "opens"})
    with Session(engine) as sess:
        sess.delete(sess.exec(select(Enrollment).where(Enrollment.course_id == world.course.id)).first())
        sess.commit()
    done = world.client.post(f"/courses/{world.course.id}/content-assistant/{job['id']}/dates/apply",
                             data={"csrf": _csrf(world)}, headers=HTMX)
    assert "data-dates-refused" in done.text and launched == []


# ── the desktop's scheduler ───────────────────────────────────────────────────

@pytest.fixture
def program(world, monkeypatch):
    monkeypatch.setattr(jobs, "has_live_job", lambda email: False)
    monkeypatch.setattr(win, "keep_awake", lambda on: None)
    did = []
    monkeypatch.setattr(scheduled, "send", did.append)
    made = desk.Scheduler(lambda: world.professor.id)
    made.did = did
    return made


def test_on_its_day_it_goes_without_asking_and_later_it_asks(world, program, monkeypatch):
    _confirm(world, _ask(world, "In 3 days tell them", when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"}))
    row = _due()
    monkeypatch.setattr(scheduled, "on_its_day", lambda row: True)
    program.step()
    assert program.did == [row.id] and program.waiting() == []

    monkeypatch.setattr(scheduled, "on_its_day", lambda row: False)
    monkeypatch.setattr(desk.preferences, "read", lambda: {"ask": False})  # even with the question turned off
    program.step()
    assert program.did == [row.id] and [task.key for task in program.waiting()] == [f"message:{row.id}"]
    program.start_now([f"message:{row.id}"])
    program.step()
    assert program.did == [row.id, row.id]


def test_a_week_late_it_is_not_sent_any_more(world, program):
    _confirm(world, _ask(world, "In 3 days tell them", when={"at": f"{_now() + 3 * DAY:%Y-%m-%d %H:%M}"}))
    _due(ago=8 * DAY)
    program.step()
    assert _row().state == "missed" and program.did == [] and program.waiting() == []
    assert "It wasn’t sent" in world.client.get(f"/courses/{world.course.id}/scheduled").text


@pytest.mark.parametrize("prompt, kind, answer", [
    ("When Partial 2 opens, send everyone a friendly reminder", "message", "message"),
    ("Cuando abra el parcial 2 avísales a todos", "message", "message"),
    ("Cuando cierre el parcial 1, califícalo", "dates", "dates"),
    ("When does Partial 2 open", "dates", "question"),
    ("¿Cuándo abre el parcial 2?", "message", "question"),
    ("Cuando cierra el parcial 2", "dates", "question"),
])
def test_a_request_that_starts_with_when_is_not_always_a_question(monkeypatch, prompt, kind, answer):
    monkeypatch.setattr(gemini, "generate", lambda **kwargs: gemini.AiResult(ok=True, text=json.dumps({"kind": kind}), calls=1))
    assert REAL_ROUTE(prompt)[0] == answer
