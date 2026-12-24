"""Task 23 step 2: date changes asked in the Course Assistant chat, applied on the Dates page."""

import json
import re
from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlmodel import Session, select

from musai.ai import gemini
from musai.assistant import course_dates, course_reader, course_start
from musai.config import settings
from musai.coursedates import editor
from musai.models import Course, CourseSchedule, Professor
import musai.web.app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_content, routes_dates
from tests.test_content_assistant import pilot, wait  # noqa: F401  (pytest fixture)
from tests.test_course_questions import REAL_ROUTE


@pytest.fixture(autouse=True)
def course_already_read(monkeypatch):
    """These tests are about the dates; a course that was never read is `tests/test_course_start.py`."""
    monkeypatch.setattr(course_start, "ensure_read", lambda *args, **kwargs: (False, ""))


DEFINITIONS = [{"key": "PARCIAL 1", "label": "Partial 1", "special": False},
               {"key": "PARCIAL 2", "label": "Partial 2", "special": False},
               {"key": "EXAMEN FINAL ORDINARIO", "label": "Ordinary Final Exam", "special": False}]


def _plan():
    return editor.Schedule(starts=date(2027, 1, 11), ends=date(2027, 5, 2), windows={
        "PARCIAL 1": editor.Window(opens=datetime(2027, 1, 11), closes=datetime(2027, 2, 21, 23, 59),
                                   exam_opens=datetime(2027, 2, 20), exam_closes=datetime(2027, 2, 21, 23, 59)),
        "PARCIAL 2": editor.Window(opens=datetime(2027, 2, 22), closes=datetime(2027, 4, 4, 23, 59)),
        "EXAMEN FINAL ORDINARIO": editor.Window(opens=datetime(2027, 4, 5), closes=datetime(2027, 5, 2, 23, 59)),
    })


def test_moving_a_period_moves_its_whole_window_and_nothing_else():
    current = _plan()
    draft = course_dates.plan_date_change(current, {"periods": [{"period": "PARCIAL 2", "move_days": 7}]}, DEFINITIONS)
    assert draft.windows["PARCIAL 2"].opens == datetime(2027, 3, 1)
    assert draft.windows["PARCIAL 2"].closes == datetime(2027, 4, 11, 23, 59)
    assert draft.windows["PARCIAL 1"] == current.windows["PARCIAL 1"]
    assert (draft.starts, draft.ends) == (current.starts, current.ends)
    rows = course_dates.changed_periods(current, draft, DEFINITIONS)
    assert [row["key"] for row in rows] == ["PARCIAL 2"]
    assert rows[0]["closes"] == ["2027-04-04 23:59", "2027-04-11 23:59"]


def test_extending_moves_the_close_and_an_exam_that_ends_there_keeps_its_length():
    draft = course_dates.plan_date_change(_plan(), {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]},
                                          DEFINITIONS)
    window = draft.windows["PARCIAL 1"]
    assert window.opens == datetime(2027, 1, 11) and window.closes == datetime(2027, 2, 23, 23, 59)
    assert window.exam_closes == window.closes and window.exam_opens == datetime(2027, 2, 22)


def test_exact_dates_and_a_whole_calendar_slide():
    exact = course_dates.plan_date_change(_plan(), {"periods": [
        {"period": "PARCIAL 2", "opens": "2027-02-23 08:00", "closes": "2027-04-09"}]}, DEFINITIONS)
    assert exact.windows["PARCIAL 2"].opens == datetime(2027, 2, 23, 8, 0)
    assert exact.windows["PARCIAL 2"].closes == datetime(2027, 4, 9, 23, 59)
    slid = course_dates.plan_date_change(_plan(), {"course_move_days": 7, "periods": []}, DEFINITIONS)
    assert (slid.starts, slid.ends) == (date(2027, 1, 18), date(2027, 5, 9))
    assert all(slid.windows[key].opens == _plan().windows[key].opens + timedelta(days=7) for key in slid.windows)


@pytest.mark.parametrize("edits, words", [
    ({"periods": [{"period": "PARCIAL 9", "move_days": 1}]}, "Choose a grading period"),
    ({"periods": [{"period": "PARCIAL 1", "move_days": 1}, {"period": "PARCIAL 1", "move_days": 2}]},
     "Choose a grading period"),
    ({"periods": [{"period": "PARCIAL 1", "move_days": 121}]}, "at most 120 days"),
    ({"periods": [{"period": "PARCIAL 1", "move_days": True}]}, "whole days"),
    ({"periods": [{"period": "PARCIAL 1", "shift": 3}]}, "could not be read"),
    ({"periods": [], "delete_everything": True}, "could not be read"),
    ({"periods": [{"period": "PARCIAL 1", "closes": "next Friday"}]}, "year-month-day"),
    ({"periods": [{"period": "EXAMEN FINAL ORDINARIO", "extend_days": 10}]}, "fit inside the course dates"),
])
def test_the_planner_refuses_before_anything_else_runs(edits, words):
    with pytest.raises((editor.DateError, ValidationError)) as refused:
        course_dates.plan_date_change(_plan(), edits, DEFINITIONS)
    assert words in editor.error_message(refused.value)


def test_the_proposal_text_is_spanish_for_a_spanish_professor():
    current = _plan()
    draft = course_dates.plan_date_change(current, {"periods": [{"period": "PARCIAL 2", "move_days": 7}]}, DEFINITIONS)
    text = course_dates.describe(current, draft, course_dates.changed_periods(current, draft, DEFINITIONS), 4, "es")
    assert "Cambios de fechas propuestos" in text and "**Parcial 2**" in text and "abre lun 22 feb 2027, 00:00 → lun 1 mar 2027, 00:00" in text
    assert "4 actividades de Moodle" in text and "Proposed" not in text and "would" not in text


def test_date_commands_reach_the_router_and_plain_commands_do_not():
    for prompt in ("Move Parcial 2 a week later", "Extiende el primer parcial dos días", "Push the final exam back 3 days",
                   "Close Parcial 2 on Friday at 11pm", "Recorre todo el calendario una semana"):
        assert course_reader.needs_router(prompt), prompt
    for prompt in ("Add a quiz on present perfect", "Hide the Unit 2 forum", "Move the Unit 3 forum to tab 2"):
        assert not course_reader.needs_router(prompt), prompt


def test_the_router_can_answer_dates(monkeypatch):
    replies = iter(['{"kind": "dates"}', '{"kind": "delete"}'])
    monkeypatch.setattr(gemini, "generate", lambda **kwargs: gemini.AiResult(ok=True, text=next(replies), calls=1))
    assert REAL_ROUTE("Move Parcial 2 a week later")[0] == course_reader.DATES
    assert REAL_ROUTE("Something odd")[0] == course_reader.CHANGE


def _fake(monkeypatch, edits):
    calls = []

    def generate(**kwargs):
        profile = kwargs["profile"].name
        calls.append((profile, kwargs))
        if profile == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": "dates"}), calls=1, tokens_in=80, tokens_out=3)
        assert profile == "course_dates", profile
        return gemini.AiResult(ok=True, text=json.dumps(edits), calls=1, tokens_in=400, tokens_out=30)

    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    return calls


@pytest.fixture
def chat(pilot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    engine = routes_content.engine
    monkeypatch.setattr(course_dates, "engine", engine)
    monkeypatch.setattr(course_start, "engine", engine)  # or it reads another test's course with the same number
    monkeypatch.setattr(routes_dates, "engine", engine)
    return pilot, engine


def test_a_date_change_is_planned_in_the_chat_and_opened_on_the_dates_page(chat, monkeypatch):
    (client, _, (professor_id, _staging, course_id), writes, _), engine = chat
    calls = _fake(monkeypatch, {"periods": [{"period": "PARCIAL 2", "move_days": 7}]})
    csrf = routes_content._csrf(professor_id, course_id)
    client.post(f"/courses/{course_id}/content-assistant/propose",
                data={"prompt": "Move Parcial 2 a week later", "csrf": csrf}, headers={"X-MUSAI-Fragment": "turn"})
    job = wait(settings.owner_email)

    assert [name for name, _ in calls] == ["course_router", "course_dates"]
    sent = json.loads(calls[1][1]["contents"])
    assert sent["request"] == "Move Parcial 2 a week later" and "PARCIAL 2" in [p["key"] for p in sent["plan"]["periods"]]
    assert calls[1][1]["response_schema"]["properties"]["periods"]["items"]["properties"]["period"]["enum"][:2] == [
        "PARCIAL 1", "PARCIAL 2"]
    result = job["result"]
    assert result["ok"] and result["route"] == "dates" and result["proposal"]["actions"] == [] and writes == []
    assert result["dates"]["periods"] == ["PARCIAL 2"]
    assert result["answer"]["review_url"] == f"/courses/{course_id}/cronograma?draft={job['id']}"
    # Nothing saved: the plan row holds no date plan yet.
    with Session(engine) as sess:
        row = sess.exec(select(CourseSchedule).where(CourseSchedule.course_id == course_id)).first()
        assert row is None or "date_editor" not in json.loads(row.data_json or "{}")
        course = sess.get(Course, course_id)
        terms, _ = editor.definitions(sess, course)
        saved = editor.load(sess, course, terms)
    card = client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert "data-answer-review" in card and "Proposed date changes" in card and "Review proposal" not in card

    page = client.get(result["answer"]["review_url"])
    moved = (saved.windows["PARCIAL 2"].closes + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
    assert page.status_code == 200
    assert re.search(r'name="period_PARCIAL 2_closes"[^>]*value="' + moved, page.text)
    assert 'value="confirm"' not in page.text  # Preview only: saving is the page's own review


def test_a_draft_belongs_to_its_course_and_professor(chat, monkeypatch):
    (client, _, (professor_id, staging_id, course_id), _, _), engine = chat
    _fake(monkeypatch, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]})
    csrf = routes_content._csrf(professor_id, course_id)
    client.post(f"/courses/{course_id}/content-assistant/propose", data={"prompt": "Extend Parcial 1 by two days", "csrf": csrf})
    job = wait(settings.owner_email)
    assert job["result"]["answer"]["review_url"]
    with Session(engine) as sess:  # another course of the same professor: not this draft's
        other = Course(professor_id=professor_id, semester_id=sess.get(Course, course_id).semester_id,
                       subject="English II", level=2, group_code="OTHER", moodle_course_id="163",
                       moodle_server="virtual3")
        sess.add(other)
        sess.commit()
        other_id = other.id
    assert client.get(f"/courses/{other_id}/cronograma?draft={job['id']}").status_code == 404
    assert client.get(f"/courses/{course_id}/cronograma?draft={job['id'] + 999}").status_code == 404


def test_an_unclear_request_gets_a_question_back_and_no_link(chat, monkeypatch):
    (client, _, (professor_id, _staging, course_id), writes, _), _engine = chat
    _fake(monkeypatch, {"periods": [], "unclear": "Which partial do you mean?"})
    csrf = routes_content._csrf(professor_id, course_id)
    client.post(f"/courses/{course_id}/content-assistant/propose", data={"prompt": "Move the exam later", "csrf": csrf})
    result = wait(settings.owner_email)["result"]
    assert result["ok"] and result["answer"]["text"] == "Which partial do you mean?"
    assert "review_url" not in result["answer"] and "dates" not in result and writes == []


def test_a_refused_change_is_explained_in_the_chat(chat, monkeypatch):
    (client, _, (professor_id, _staging, course_id), _, _), _engine = chat
    _fake(monkeypatch, {"periods": [{"period": "PARCIAL 1", "move_days": 500}]})
    csrf = routes_content._csrf(professor_id, course_id)
    client.post(f"/courses/{course_id}/content-assistant/propose", data={"prompt": "Move Parcial 1 way later", "csrf": csrf})
    result = wait(settings.owner_email)["result"]
    assert result["ok"] and "at most 120 days" in result["answer"]["text"] and "review_url" not in result["answer"]


def test_a_course_the_dates_page_refuses_gets_a_plain_no_without_a_gemini_call(chat, monkeypatch):
    (client, _, (professor_id, staging_id, _prod), _, _), _engine = chat
    from musai import moodle_spaces
    # A Capacitación course outside the owner's testing workspace (the owner's own opens since December 19).
    monkeypatch.setattr(moodle_spaces, "capacitacion_testing", lambda professor, course: False)
    calls = _fake(monkeypatch, {"periods": [{"period": "PARCIAL 1", "move_days": 1}]})
    csrf = routes_content._csrf(professor_id, staging_id)
    client.post(f"/courses/{staging_id}/content-assistant/propose", data={"prompt": "Move Parcial 1 a day later", "csrf": csrf})
    result = wait(settings.owner_email)["result"]
    assert [name for name, _ in calls] == ["course_router"]
    assert "can't be changed through MUS+AI" in result["answer"]["text"] and "review_url" not in result["answer"]


def test_the_text_says_when_other_periods_change_too_and_when_the_plan_is_a_suggestion():
    current = _plan()
    draft = course_dates.plan_date_change(current, {"periods": [{"period": "PARCIAL 2", "move_days": 7}]}, DEFINITIONS)
    rows = course_dates.changed_periods(current, draft, DEFINITIONS)
    text = course_dates.describe(current, draft, rows, 5, "en", others=3, saved=False)
    assert "5 Moodle activities would get new dates." in text
    assert "also sets 3 activities in other periods" in text and "no saved date plan yet" in text
    none = course_dates.describe(current, draft, rows, 0, "en")
    assert "No Moodle activity in these periods would change" in none and "other periods" not in none


# ── turn B: confirming from the chat card ─────────────────────────────────────

def _dated_chat(my_course, sign_in, monkeypatch, edits, *, saved_plan=True):
    from tests.test_dates_editor import _course

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    client, professor, course, _assignment = _course(my_course, sign_in)
    if saved_plan:
        from musai.coursedates import store
        from musai.db import engine

        with Session(engine) as sess:
            terms, _ = editor.definitions(sess, course)
            store.save_settings(sess, course.id, date_editor=editor.load(sess, course, terms).model_dump(mode="json"))
    _fake(monkeypatch, edits)
    csrf = routes_content._csrf(professor.id, course.id)
    client.post(f"/courses/{course.id}/content-assistant/propose",
                data={"prompt": "Extend Parcial 1 by two days", "csrf": csrf})
    job = wait(professor.email)
    launched = []  # the Moodle job is not run: only that it starts, once (the chat job itself has finished)
    monkeypatch.setattr(routes_dates.jobs, "launch", lambda job_id, *args, **kwargs: launched.append(job_id))
    return client, professor, course, job, csrf, launched


def test_the_chat_card_confirms_the_date_change_with_the_pages_seal(my_course, sign_in, monkeypatch):
    from musai import jobs
    from musai.db import engine

    client, professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]})
    dates = job["result"]["dates"]
    assert dates["approval"] and dates["writable"] >= 1 and job["result"]["answer"]["applicable"]
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        before = editor.load(sess, course, terms).windows["PARCIAL 1"].closes
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-dates-apply" in card and "Confirm and apply" in card and "Review on the Dates page" in card

    apply = f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply"
    assert client.post(apply, data={"csrf": "nope"}, headers={"HX-Request": "true"}).status_code == 403
    assert not launched
    done = client.post(apply, data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert done.status_code == 200 and 'id="dates-progress"' in done.text and len(launched) == 1
    with Session(engine) as sess:
        assert editor.load(sess, course, terms).windows["PARCIAL 1"].closes == before + timedelta(days=2)
    after = jobs.get(job["id"], owner=professor.email)["result"]
    assert after["dates"]["applied"] == launched[0] and after["proposal"]["memo"].startswith("Date changes confirmed")
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-dates-applied" in card and "data-dates-apply " not in card
    again = client.post(apply, data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-dates-refused" in again.text and "Ask again in the chat" in again.text and len(launched) == 1


def test_an_applied_proposal_is_not_offered_again(my_course, sign_in, monkeypatch):
    """Codex's 22F review: replaying "two days more" on the plan that already holds them gave four."""
    client, _professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]})
    draft = f"/courses/{course.id}/cronograma?draft={job['id']}"
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply",
                       data={"csrf": csrf}, headers={"HX-Request": "true"})
    # The card's review link goes, in the page now (htmx out-of-band) and in the stored turn.
    assert f'delete:a[data-answer-review][href$="?draft={job["id"]}"]' in done.text
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-answer-review" not in card and "data-dates-applied" in card
    # An old link, or the card in another tab, opens the Moodle run instead of a second preview.
    old = client.get(draft, follow_redirects=False)
    assert old.status_code == 303 and old.headers["location"].endswith(f"/cronograma?job_id={launched[0]}")


def test_a_proposal_saved_on_the_dates_page_is_not_replayed(my_course, sign_in, monkeypatch):
    """Applied from the Dates page instead: the chat job never hears of it, the plan's hash does."""
    from musai.coursedates import store
    from musai.db import engine

    client, _professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]})
    draft = f"/courses/{course.id}/cronograma?draft={job['id']}"
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        planned = course_dates.plan_date_change(editor.load(sess, course, terms), job["result"]["dates"]["edits"],
                                                terms)
        store.save_settings(sess, course.id, date_editor=planned.model_dump(mode="json"))
    page = client.get(draft).text
    assert "changed since this chat proposal" in page
    shown = planned.windows["PARCIAL 1"].closes
    assert shown.strftime("%Y-%m-%d") in page
    assert (shown + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M") not in page  # not moved a second time
    refused = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply",
                          data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "changed since this proposal" in refused.text and not launched


def test_a_plan_saved_after_the_proposal_refuses_the_chat_confirm(my_course, sign_in, monkeypatch):
    from musai.coursedates import store
    from musai.db import engine

    client, _professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]})
    with Session(engine) as sess:
        store.save_settings(sess, course.id, shifts=[])  # the plan row moves on after the card was shown
    apply = f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply"
    refused = client.post(apply, data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-dates-refused" in refused.text and "changed since this proposal" in refused.text and not launched
    plain = client.post(apply, data={"csrf": csrf})
    assert plain.status_code == 303 and plain.headers["location"].endswith(f"/cronograma?draft={job['id']}")


def test_a_suggested_plan_is_never_confirmed_from_the_chat(my_course, sign_in, monkeypatch):
    client, _professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]}, saved_plan=False)
    result = job["result"]
    assert not result["dates"]["approval"] and not result["answer"]["applicable"] and not result["dates"]["saved_plan"]
    assert "no saved date plan yet" in result["answer"]["text"] and "Open the Dates page" in result["answer"]["text"]
    card = client.get(f"/courses/{course.id}/content-assistant/{job['id']}").text
    assert "data-dates-apply" not in card and "data-answer-review" in card
    apply = f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply"
    assert "data-dates-refused" in client.post(apply, data={"csrf": csrf}, headers={"HX-Request": "true"}).text
    assert not launched


def test_capacitacion_opens_dates_and_the_gradebook_for_the_owners_testing_only(chat, monkeypatch):
    """The owner, December 19, 2026: the Dates page and the Gradebook open in Capacitación for testing."""
    from musai import moodle_spaces
    (client, _, (professor_id, staging_id, _prod), _, _), engine = chat
    calls = _fake(monkeypatch, {"periods": [{"period": "PARCIAL 1", "move_days": 1}]})
    client.post(f"/courses/{staging_id}/content-assistant/propose",
                data={"prompt": "Move Parcial 1 a day later", "csrf": routes_content._csrf(professor_id, staging_id)})
    result = wait(settings.owner_email)["result"]
    assert [name for name, _ in calls] == ["course_router", "course_dates"] and result["route"] == "dates"
    assert client.get(f"/courses/{staging_id}/cronograma").status_code == 200
    assert client.get(f"/courses/{staging_id}/grades", follow_redirects=False).status_code == 200
    page = client.get(f"/courses/{staging_id}/workspace/dates", follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"].endswith(f"/courses/{staging_id}/cronograma")
    grading = client.get(f"/courses/{staging_id}/workspace/grading")
    assert grading.status_code == 200 and "data-workspace-gradebook" in grading.text
    with Session(engine) as sess:
        course = sess.get(Course, staging_id)
        assert course.catalog_only and moodle_spaces.capacitacion_testing(
            sess.get(Professor, professor_id), course)
    # Without the owner's development workspace, Capacitación stays as before.
    monkeypatch.setattr(moodle_spaces, "development_access", lambda professor: False)
    with Session(engine) as sess:
        assert not moodle_spaces.dates_and_gradebook(sess.get(Professor, professor_id), sess.get(Course, staging_id))


# ── Late work from the chat (the owner, December 21, 2026: "a different base grade for a later window") ──

def test_a_period_gets_its_own_late_window_and_base():
    current = _plan()
    draft = course_dates.plan_date_change(current, {"periods": [
        {"period": "PARCIAL 2", "late": {"days": 3, "base": 70}}]}, DEFINITIONS)
    late = draft.windows["PARCIAL 2"].late
    assert (late.enabled, late.minutes, late.base) == (True, 3 * 1440, 70)
    assert draft.windows["PARCIAL 1"].late is None and not draft.late.enabled  # nothing else changes
    rows = course_dates.late_changes(current, draft, DEFINITIONS)
    assert rows == [{"key": "PARCIAL 2", "label": "Partial 2", "custom": False,
                     "before": (False, "", None), "after": (True, "2027-04-07 23:59", 70)}]
    assert course_dates.changed_periods(current, draft, DEFINITIONS) == []
    text = course_dates.describe(current, draft, [], 2, "en", late=rows)
    assert "- **Partial 2**, late work: off → until Wed 7 Apr 2027, 23:59, worth 70%" in text
    assert "- **Parcial 2**, entregas tardías: desactivada → hasta mié 7 abr 2027, 23:59, valen 70%" in course_dates.describe(
        current, draft, [], 2, "es", late=rows)


def test_late_work_for_the_whole_course_an_exact_close_and_turning_it_off():
    current = _plan()
    every = course_dates.plan_date_change(current, {"course_late": {"until_course_end": True, "base": 80}}, DEFINITIONS)
    assert every.late.enabled and every.late.base == 80 and every.late.minutes is None
    assert [row["key"] for row in course_dates.late_changes(current, every, DEFINITIONS)] == [
        "PARCIAL 1", "PARCIAL 2", "EXAMEN FINAL ORDINARIO"]
    # A period's own late work in the same request wins over the course's.
    mixed = course_dates.plan_date_change(current, {"course_late": {"days": 2, "base": 80}, "periods": [
        {"period": "PARCIAL 1", "late": {"closes": "2027-02-26 18:00", "base": 60}}]}, DEFINITIONS)
    assert mixed.windows["PARCIAL 1"].late.ends == datetime(2027, 2, 26, 18, 0) and mixed.windows["PARCIAL 1"].late.base == 60
    assert mixed.windows["PARCIAL 2"].late is None and mixed.late.minutes == 2 * 1440
    # Only the base changes: the window keeps its length.
    rebased = course_dates.plan_date_change(mixed, {"periods": [{"period": "PARCIAL 1", "late": {"base": 50}}]}, DEFINITIONS)
    assert rebased.windows["PARCIAL 1"].late.ends == datetime(2027, 2, 26, 18, 0) and rebased.windows["PARCIAL 1"].late.base == 50
    off = course_dates.plan_date_change(mixed, {"periods": [{"period": "PARCIAL 1", "late": {"enabled": False}}]}, DEFINITIONS)
    assert not off.windows["PARCIAL 1"].late.enabled
    assert course_dates.late_changes(mixed, off, DEFINITIONS)[0]["after"] == (False, "", None)
    # Moving a period moves its exact late close with it.
    moved = course_dates.plan_date_change(mixed, {"periods": [{"period": "PARCIAL 1", "move_days": 7}]}, DEFINITIONS)
    assert moved.windows["PARCIAL 1"].late.ends == datetime(2027, 3, 5, 18, 0)


@pytest.mark.parametrize("late", [{"base": 120}, {"base": -5}, {"days": 0, "closes": "2027-04-08", "base": 70},
                                  {"days": 3, "until_course_end": True}, {"days": 90}, {"surprise": 1}, {},
                                  {"closes": "2027-04-01 10:00"}, {"enabled": "no"}])
def test_late_work_that_cannot_be_planned_is_refused(late):
    if late == {"days": 0, "closes": "2027-04-08", "base": 70}:
        # "days": 0 counts as not given: this one is a valid exact close.
        assert course_dates.plan_date_change(_plan(), {"periods": [{"period": "PARCIAL 2", "late": late}]}, DEFINITIONS)
        return
    with pytest.raises((editor.DateError, ValueError)):
        course_dates.plan_date_change(_plan(), {"periods": [{"period": "PARCIAL 2", "late": late}]}, DEFINITIONS)


def test_special_exams_take_no_late_work():
    definitions = DEFINITIONS + [{"key": "EXTRAORDINARIO", "label": "Extraordinary exam", "special": True}]
    plan = _plan().model_copy(update={"ends": date(2027, 5, 2), "windows": {**_plan().windows, "EXTRAORDINARIO": editor.Window(
        opens=datetime(2027, 5, 10), closes=datetime(2027, 5, 12, 23, 59))}})
    with pytest.raises(editor.DateError, match="late extensions for regular periods"):
        course_dates.plan_date_change(plan, {"periods": [{"period": "EXTRAORDINARIO", "late": {"days": 2}}]}, definitions)
    everyone = course_dates.plan_date_change(plan, {"course_late": {"days": 2, "base": 70}}, definitions)
    assert "EXTRAORDINARIO" not in {row["key"] for row in course_dates.late_changes(plan, everyone, definitions)}


@pytest.mark.parametrize("switch", [True, False])
def test_a_late_window_asked_in_the_chat_is_confirmed_and_saved(my_course, sign_in, monkeypatch, switch):
    """Only late work changes: the card still counts it as a change, offers the confirm, and saves the policy.
    With the owner's scheduled-work switch off, late work can't open on its own, and the chat says so."""
    from musai import scheduled_work
    from musai.db import engine

    monkeypatch.setattr(scheduled_work, "enabled", lambda sess=None: switch)
    client, _professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "late": {"days": 3, "base": 70}}]})
    result = job["result"]
    if not switch:
        assert "Scheduled work is off" in result["answer"]["text"] and "late work" not in result["answer"]["text"]
        assert not result.get("dates")
        return
    assert "late work: off → until" in result["answer"]["text"] and "worth 70%" in result["answer"]["text"]
    assert result["dates"]["approval"] and result["answer"]["applicable"]
    assert "late work until" in result["proposal"]["memo"]
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply",
                       data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        late = editor.load(sess, course, terms).windows["PARCIAL 1"].late
    assert (late.enabled, late.minutes, late.base) == (True, 3 * 1440, 70)


@pytest.mark.parametrize("prompt", ["Accept late work in Parcial 2 for 2 days at 70%", "No late work", "acepta tareas tarde",
                                    "ya no aceptes trabajos tardíos"])
def test_late_work_requests_reach_the_router_which_knows_them(prompt):
    """Found live (December 21, 2026): the router had never heard of late work and sent it to content changes."""
    from musai.assistant import course_reader

    assert course_reader.needs_router(prompt) and "LATE WORK" in course_reader.ROUTER_SYSTEM
