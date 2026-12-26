"""What the app learns from how it is used: numbers per day, never words (the owner, December 23, 2026)."""

import json
import re
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, select

from musai import diagnostics, retention, use_counts
from musai.db import engine
from musai.models import AppSetting, JobRequest, UseCount
from musai.semesters import today_local
from tests.test_content_assistant import pilot  # noqa: F401
from tests.test_content_changes import chat  # noqa: F401

ME, OTHER = "counting@uach.mx", "counting.other@uach.mx"
ENDS = [
    ({"route": "question", "answer": {"text": "Ana 9"}}, "done", ("question", "answered")),
    ({"route": "dates", "answer": {}, "dates": {"approval": "x"}}, "done", ("dates", "waiting")),
    ({"route": "dates", "answer": {}, "dates": {"applied": 4}}, "done", ("dates", "approved")),
    ({"route": "dates", "answer": {"text": "Which partial?"}}, "done", ("dates", "not_done")),
    ({"route": "mapping", "answer": {}, "mapping": {"declined": True, "saved": False}}, "done", ("mapping", "declined")),
    ({"route": "partials", "answer": {}, "sega": {"approval": "x", "check": 3}}, "done", ("partials", "waiting")),
    ({"route": "partials", "answer": {}, "sega": {"save": 9}}, "done", ("partials", "approved")),
    ({"route": "gradebook", "answer": {}, "refreshed": 8}, "done", ("gradebook", "approved")),
    ({"route": "inbox", "answer": {}, "inbox": {"count": 0}}, "done", ("inbox", "answered")),
    ({"route": "message", "answer": {}, "message": {"sent": None, "approval": "x"}}, "done", ("message", "waiting")),
    ({"proposal": {"actions": [{"kind": "quiz"}]}}, "done", ("change", "waiting")),
    ({"proposal": {"actions": [{"kind": "quiz"}]}, "decision": "approve", "completed": [{}]}, "done", ("change", "approved")),
    ({"proposal": {"actions": [{"kind": "quiz"}]}, "decision": "decline"}, "done", ("change", "declined")),
    ({"proposal": {"actions": [], "message": "I can't do that."}}, "done", ("change", "not_done")),
    ({"error": "Moodle did not respond."}, "failed", ("change", "failed")),
    ({"paused": True, "proposal": {"actions": [{}]}}, "failed", ("change", "waiting")),
    ({"route": "question"}, "running", None),
]


@pytest.mark.parametrize("result, status, ended", ENDS)
def test_how_a_request_ended(result, status, ended):
    assert use_counts.outcome(status, result) == ended


@pytest.fixture
def desk(monkeypatch):
    def clean(sess):
        for row in [*sess.exec(select(JobRequest).where(JobRequest.requested_by.in_((ME, OTHER)))),
                    *sess.exec(select(UseCount).where(UseCount.actor.in_((ME, OTHER))))]:
            sess.delete(row)
        sess.commit()

    monkeypatch.setattr(use_counts, "sharing", lambda: True)
    use_counts._opened.clear()
    with Session(engine) as sess:
        clean(sess)
        yield sess
        sess.rollback()
        clean(sess)


def asked(sess, result, status="done", *, ago=0, email=ME):
    job = JobRequest(kind="content_assistant", requested_by=email, status=status, result_json=json.dumps(result),
                     created_at=datetime.utcnow() - timedelta(days=ago), params_json='{"prompt": "Oculta el examen de Ana"}')
    sess.add(job)
    sess.commit()
    return job.id


def test_only_numbers_and_known_words_are_told(desk):
    asked(desk, {"route": "question", "answer": {"text": "Ana López tiene 9"}, "vote": "down", "why": "wrong"})
    asked(desk, {"route": "Ana López", "answer": {"text": "x"}, "vote": "María", "why": "Ana"})
    asked(desk, {"route": "dates", "answer": {}}, email=OTHER)
    asked(desk, {"route": "dates", "answer": {}}, ago=40)
    use_counts.opened(ME, "/courses/{course_id}/grades")
    use_counts.opened(ME, "/courses/{course_id}/grades")
    use_counts.opened(ME, "/courses/{course_id}/grades/marks/{activity_id}/{matricula}")
    use_counts.mood(ME, "good")
    use_counts.mood(ME, "I hate it")
    told = use_counts.totals(ME)
    assert told == {today_local().isoformat(): {
        "chat.question.answered": 1, "vote.question.down": 1, "why.wrong": 1, "chat.change.not_done": 1, "page.gradebook": 2, "mood.good": 1}}
    assert use_counts.totals(ME) == told, "telling it twice adds nothing"


def test_a_professor_who_said_no_tells_nothing(desk, monkeypatch):
    job = asked(desk, {"route": "question", "answer": {}})
    monkeypatch.setattr(use_counts, "sharing", lambda: False)
    use_counts.opened(ME, "/")
    assert use_counts.totals(ME) == {} and not use_counts._opened
    assert use_counts.strip({"id": job, "status": "done", "result": {"route": "question"}}, ME) is None, "no thumbs either"


def test_the_switch_is_personal(desk, monkeypatch):
    from musai import paths
    from musai.desktop import preferences

    monkeypatch.undo()
    monkeypatch.setattr(paths, "MODE", paths.DESKTOP)
    kept = desk.get(AppSetting, preferences.KEY)
    kept = kept and kept.value
    try:
        preferences.save(who=ME, share_use=False)
        assert use_counts.sharing() is False
        preferences.belong_to(OTHER)
        assert use_counts.sharing() is True, "someone else's choice"
    finally:
        desk.expire_all()
        row = desk.get(AppSetting, preferences.KEY)
        if kept is None:
            desk.delete(row)
        else:
            row.value = kept
        desk.commit()


def test_the_question_comes_rarely_and_never_over_a_decision(desk):
    answered = {"id": 1, "status": "done", "result": {"route": "question", "answer": {}}}
    for _ in range(use_counts.ASK_AFTER - 1):
        asked(desk, {"route": "question"})
    assert use_counts.strip(answered, ME) == {"vote": "", "why": ""}, "too early"
    asked(desk, {"route": "question"})
    assert use_counts.strip(answered, ME) == {"mood": True}
    assert use_counts.strip({**answered, "result": {"route": "dates", "dates": {"approval": "x"}}}, ME) is None, "it waits for Approve"
    assert use_counts.strip({**answered, "status": "running", "running": True}, ME) is None
    use_counts.mood(ME, "dismissed")
    assert use_counts.strip(answered, ME) == {"vote": "", "why": ""}, "not again after a no"
    row = desk.exec(select(UseCount).where(UseCount.actor == ME)).one()
    row.day -= use_counts.ASK_EVERY
    desk.add(row)
    desk.commit()
    assert use_counts.strip(answered, ME) == {"mood": True}, "two weeks later"


def test_the_cloud_replaces_a_day_and_takes_nothing_but_counts(desk):
    today = today_local()
    use_counts.write_down(desk, ME, 5, {today: {"chat.dates.waiting": 2, "page.gradebook": 1}})
    use_counts.write_down(desk, ME, 6, {today: {"chat.dates.waiting": 1}})
    use_counts.write_down(desk, ME, 5, {today: {"chat.dates.approved": 2, "Ana López": 3, "chat.Ana.done": 1, "page.x y": 1, "mood.good": 0},
                                        today - timedelta(days=400): {"mood.good": 1}, today + timedelta(days=9): {"mood.good": 1}})
    desk.commit()
    rows = {(row.device_id, row.what, row.count) for row in desk.exec(select(UseCount).where(UseCount.actor == ME))}
    assert rows == {(5, "chat.dates.approved", 2), (6, "chat.dates.waiting", 1)}

    seen = use_counts.summary(desk, today, today)
    dates = next(row for row in seen["chat"] if row["kind"] == "dates")
    assert (dates["total"], dates["approved"], dates["waiting"]) == (3, 2, 1) and seen["people"] == 1
    assert ME not in json.dumps(seen) + json.dumps(use_counts.daily(desk, today, today))
    assert (today.isoformat(), "chat.dates.approved", 2) in diagnostics.report(desk, today, today)["use_daily"]


def test_every_word_the_app_tells_is_one_the_cloud_takes():
    told = [*(f"chat.{kind}.{end}" for kind in use_counts.KINDS for end in use_counts.OUTCOMES), *(f"why.{why}" for why in use_counts.REASONS),
            *(f"vote.{kind}.{way}" for kind in use_counts.KINDS for way in ("up", "down")),
            *(f"mood.{mood}" for mood in use_counts.MOODS), *(f"page.{page}" for page in use_counts.PAGES.values())]
    assert all(use_counts._NAME.fullmatch(what) for what in told)


def test_the_pages_counted_exist():
    from musai.web.app import app

    routes = {route.path for route in app.routes}
    assert not set(use_counts.PAGES) - routes


def test_the_kinds_are_the_routers():
    from musai.assistant import course_reader

    assert set(course_reader.ROUTER_SCHEMA["properties"]["kind"]["enum"]) == set(use_counts.KINDS)


def test_the_thumbs_in_the_chat(chat, pilot, monkeypatch):  # noqa: F811
    ask, approve, _, _, _, _, course_id = chat
    client, base = pilot[0], f"/courses/{course_id}/content-assistant"
    job = ask({"kind": "hide", "target": "activity:33"})
    url, page = f"{base}/{job['id']}", lambda: client.get(f"{base}/{job['id']}").text
    csrf = re.search('name="csrf" value="([^"]+)"', page())[1]
    monkeypatch.setattr(use_counts, "_time_to_ask", lambda email: False)
    assert "data-feedback" not in page(), "nothing is shared from here"
    monkeypatch.setattr(use_counts, "sharing", lambda: True)
    assert "data-feedback" not in page(), "the card still waits for Approve"
    approve(job)
    assert "data-feedback" in page() and "It can&#39;t do it" not in page()

    def press(**data):
        return client.post(url + "/feedback", data={"csrf": csrf, **data}, headers={"HX-Request": "true"}).text

    down = press(vote="down")
    assert down.count('aria-pressed="true"') == 1 and 'value="cannot"' in down
    assert "Thanks!" in press(why="cannot") and 'value="cannot"' not in page()
    saved = client.get(url).text
    assert 'value="down" aria-pressed="true"' in saved
    assert press(vote="down").count('aria-pressed="true"') == 0, "the same thumb again takes it back"
    assert 'value="up" aria-pressed="true"' in press(vote="up")
    assert "aria-pressed" in press(why="slow") and "why" not in press(why="slow"), "only a thumb down has a reason"
    monkeypatch.setattr(use_counts, "_time_to_ask", lambda email: True)
    press(vote="up")
    asked = page()
    assert 'name="mood"' in asked and "aria-pressed" not in asked.split("data-feedback")[1]
    told = []
    monkeypatch.setattr(use_counts, "mood", lambda email, answer: told.append(answer))
    assert "Thanks!" in press(mood="good") and "Thanks!" not in press(mood="dismissed") and told == ["good", "dismissed"]
    assert client.post(url + "/feedback", data={"csrf": "x", "vote": "up"}).status_code == 403
    # The installed app has no testing space: in a Capacitación course the answer was refused, and the page said nothing.
    for module in ("musai.moodle_spaces", "musai.web.deps"):
        monkeypatch.setattr(f"{module}.capacitacion_testing", lambda professor, course: False)
    assert "Thanks!" in press(mood="good")


def test_the_cloud_forgets_after_six_months(desk):
    today = today_local()
    desk.add_all([UseCount(actor=ME, device_id=5, day=today - timedelta(days=200), what="mood.ok", count=1),
                  UseCount(actor=ME, device_id=5, day=today, what="mood.ok", count=1)])
    desk.flush()
    assert retention.clear(desk, today=today)["use_counts"] >= 1
    assert desk.exec(select(UseCount.day).where(UseCount.actor == ME)).all() == [today]
    desk.rollback()
