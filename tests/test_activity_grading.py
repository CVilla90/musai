"""Task 23 step 6C: one activity graded on its own (the owner, December 20, 2026).

"Grade the short essay when it closes", "califica la tarea 2 el viernes a las 6 pm": the date planner keeps
a list of single activities MUS+AI grades on its own, at their close or at a later time, never before. A
run grades only that activity, the work sent by its close, and never saves to SEGA (SEGA takes whole
periods). The Dates page's one switch keeps the list while it stays on and clears it when turned off.
"""
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from musai.assistant import course_dates
from musai.coursedates import editor, scheduled_grading, store
from musai.db import engine
from musai.grading import queue
from musai.models import ScheduledGradingRun
import musai.web.app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_course, routes_dates, routes_partial
from tests.test_course_dates_chat import DEFINITIONS, _plan
from tests.test_scheduling_chat import FORM, _saved, _scheduling_chat, _two_periods

DATED = {"11": {"period": "PARCIAL 1", "exam": False, "name": "Short essay"},
         "21": {"period": "PARCIAL 2", "exam": False, "name": "Second essay"}}
SPECIAL = DEFINITIONS + [{"key": "EXTRAORDINARIO", "label": "Extraordinary exam", "special": True}]


def _activities(listed, current=None, periods=(), **more):
    return course_dates.plan_date_change(current or _plan(), {"grading_schedule": {
        "periods": list(periods), "activities": listed, **more}}, DEFINITIONS, DATED)


# ── the planner ──────────────────────────────────────────────────────────────

def test_the_planner_grades_one_activity_at_its_close_or_later_never_with_sega():
    plan = _activities([{"activity": "11"}])
    assert plan.scheduled_grading and plan.grading_periods == [] and not plan.auto_sega
    assert plan.graded_activities == {"11": editor.ActivityGrading(period="PARCIAL 1")}
    assert course_dates.covered(plan, DEFINITIONS) == []  # no period is graded as a whole
    later = _activities([{"activity": "21", "at": "2027-04-09 18:00"}], current=plan)
    assert set(later.graded_activities) == {"21"} and later.graded_activities["21"].at == datetime(2027, 4, 9, 18)
    # A time equal to the close follows the close when the dates change later.
    assert _activities([{"activity": "11", "at": "2027-02-21 23:59"}]).graded_activities["11"].at is None
    # Asking for SEGA with no whole period changes nothing: SEGA takes periods.
    assert not _activities([{"activity": "11"}], sega=True).auto_sega
    # Periods and activities together; a request about periods only keeps the activities.
    both = course_dates.plan_date_change(plan, {"grading_schedule": {"periods": ["PARCIAL 2"], "sega": True}},
                                         DEFINITIONS, DATED)
    assert both.grading_periods == ["PARCIAL 2"] and both.auto_sega and set(both.graded_activities) == {"11"}
    # An empty list stops the activities; with no period left, scheduled grading is off.
    off = _activities([], current=plan)
    assert not off.scheduled_grading and off.graded_activities == {} and off.grading_periods is None

    change = course_dates.grading_change(_plan(), later, DEFINITIONS, DATED)
    assert change["before"] == change["after"] == [] and change["graded"] == ["21"]
    assert change["activities"] == [{"cmid": "21", "name": "Second essay", "before": "off", "after": "2027-04-09 18:00"}]
    text = course_dates.describe(_plan(), later, [], 0, "en", grading=change,
                                 runs=[{"activity": "Second essay", "time": "2027-04-09 18:00", "label": "Partial 2",
                                        "late": False, "sega": False}])
    assert "- **Second essay**, graded on its own: off → on Fri 9 Apr 2027, 18:00" in text
    assert "- Second essay: on Fri 9 Apr 2027, 18:00" in text and "SEGA takes grades only for a whole period" in text
    assert "Scheduled grading**" not in text  # the periods did not change


@pytest.mark.parametrize("listed, reason", [
    ([{"activity": "99"}], "Choose an activity with dates"),
    ([{"activity": "11"}, {"activity": "11"}], "Choose an activity with dates"),
    ([{"activity": "11", "at": "2027-02-20 10:00"}], "only after it closes"),
    ([{"activity": "11", "at": "2020-03-01 10:00"}], "only after it closes"),
    ([{"activity": "11", "when": "close"}], "could not be read"),
    ("11", "could not be read"),
])
def test_a_wrong_activity_schedule_is_refused(listed, reason):
    with pytest.raises(editor.DateError, match=reason):
        _activities(listed)


def test_a_time_that_has_passed_and_a_special_exam_are_refused():
    past = _plan().model_copy(update={"activities": {"11": editor.ActivityDates(
        period="PARCIAL 1", opens=datetime(2020, 1, 1), closes=datetime(2020, 1, 5, 23, 59))}})
    with pytest.raises(editor.DateError, match="hasn't passed"):
        _activities([{"activity": "11", "at": "2020-02-01 10:00"}], current=past)
    special = _plan().model_copy(update={"windows": _plan().windows | {"EXTRAORDINARIO": editor.Window(
        opens=datetime(2027, 5, 10), closes=datetime(2027, 5, 12, 23, 59))}})
    with pytest.raises(editor.DateError, match="special exam"):
        course_dates.plan_date_change(special, {"grading_schedule": {"periods": [], "activities": [
            {"activity": "31"}]}}, SPECIAL, DATED | {"31": {"period": "EXTRAORDINARIO", "exam": True, "name": "Extra"}})


def test_the_plan_keeps_activities_valid():
    with pytest.raises(ValueError):  # an empty period list needs activities
        editor.Schedule.model_validate(_plan().model_dump() | {"scheduled_grading": True, "grading_periods": []})
    with pytest.raises(ValueError):  # SEGA needs a whole period
        _activities([{"activity": "11"}]).model_validate(
            _activities([{"activity": "11"}]).model_dump() | {"auto_sega": True})
    with pytest.raises(ValueError):  # activities need scheduled grading on
        editor.Schedule.model_validate(_plan().model_dump() | {"graded_activities": {"11": {"period": "PARCIAL 1"}}})
    # A period the course loses takes its activities with it; nothing left turns scheduled grading off.
    plan = _activities([{"activity": "21"}])
    gone = editor.kept_grading(plan.model_copy(update={"windows": {
        key: window for key, window in plan.windows.items() if key != "PARCIAL 2"}}))
    assert not gone.scheduled_grading and gone.graded_activities == {}


def test_the_dates_page_keeps_the_activities_and_its_switch_clears_them():
    plan = _activities([{"activity": "11"}], periods=["PARCIAL 2"])
    from_page = editor.Schedule.model_validate(plan.model_dump() | {"grading_periods": None, "graded_activities": {}})
    kept = editor.carry(plan, from_page)
    assert kept.grading_periods == ["PARCIAL 2"] and set(kept.graded_activities) == {"11"}
    off = editor.carry(plan, from_page.model_copy(update={"scheduled_grading": False}))
    assert not off.scheduled_grading and off.graded_activities == {} and off.grading_periods is None


def test_the_planner_is_told_which_activities_are_graded_on_their_own(monkeypatch):
    import json

    from musai.ai import gemini

    seen = {}
    monkeypatch.setattr(gemini, "generate", lambda **kw: seen.update(kw) or gemini.AiResult(ok=True, text="{}", calls=1))
    course_dates.interpret(prompt="grade the second essay on Friday at 6 pm",
                           current=_activities([{"activity": "21", "at": "2027-04-09 18:00"}]),
                           definitions=DEFINITIONS, conversation=[], dated=DATED)
    assert json.loads(seen["contents"])["plan"]["scheduled_grading"]["activities"] == [
        {"id": "21", "at": "2027-04-09 18:00"}]
    items = seen["response_schema"]["properties"]["grading_schedule"]["properties"]["activities"]["items"]
    assert items["properties"]["activity"]["enum"] == ["11", "21"]
    assert "ONE activity" in seen["system"] and "SEGA takes whole periods" in seen["system"]


@pytest.mark.parametrize("prompt, now", [
    ("Grade homework 2", True), ("califica la tarea 3", True),
    ("Grade homework 2 on Friday at 6 pm", False), ("Califica la tarea 2 el viernes a las 6", False),
    ("grade the essay tomorrow", False), ("califica el ensayo mañana", False), ("Grade the quiz at 18:00", False),
])
def test_grading_later_skips_the_grade_now_shortcut(prompt, now):
    assert queue.is_grading_prompt(prompt) is now


# ── the runs ─────────────────────────────────────────────────────────────────

def _second_close():
    """Parcial 2's close in the fixture's plan."""
    return editor.parse(FORM, DEFINITIONS).windows["PARCIAL 2"].closes


def _course_with(my_course, sign_in, graded):
    _, professor, course = _two_periods(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        definitions, keys = editor.definitions(sess, course)
        every = editor.parse(FORM | {"scheduled_grading": "yes"}, definitions)
        schedule = every.model_copy(update={"grading_periods": [], "graded_activities": graded})
        plan, late, _ = editor.preview(sess, course, schedule, keys)
        runs = scheduled_grading.planned_runs(sess, course, schedule, keys, plan, late)
    return professor, course, schedule, plan, runs


def test_a_run_is_planned_per_activity_at_its_close_or_later(my_course, sign_in):
    later = _second_close() + timedelta(days=4)
    _, course, schedule, _, runs = _course_with(my_course, sign_in, {
        "11": editor.ActivityGrading(period="PARCIAL 1"), "21": editor.ActivityGrading(period="PARCIAL 2", at=later)})
    by_phase = {run["phase"]: run for run in runs}
    assert set(by_phase) == {"activity:11", "activity:21"}  # no period run: grading_periods is []
    essay, second = by_phase["activity:11"], by_phase["activity:21"]
    close = schedule.windows["PARCIAL 1"].closes
    assert essay["due_at"] == scheduled_grading._utc(close).isoformat() and essay["scope"]["closes"] == essay["due_at"]
    assert second["due_at"] == scheduled_grading._utc(later).isoformat()
    assert second["scope"]["closes"] == scheduled_grading._utc(schedule.windows["PARCIAL 2"].closes).isoformat()
    assert not essay["auto_sega"] and not second["auto_sega"]
    assert [item[1] for item in essay["scope"]["activities"]] == ["11"]


def test_an_activity_run_grades_only_its_activity_by_its_close_and_never_saves_to_sega(my_course, sign_in, monkeypatch):
    from musai.automation import credentials, sega_writer

    later = _second_close() + timedelta(days=4)
    professor, course, schedule, plan, runs = _course_with(
        my_course, sign_in, {"21": editor.ActivityGrading(period="PARCIAL 2", at=later)})
    with Session(engine, expire_on_commit=False) as sess:
        store.save_settings(sess, course.id, date_editor=schedule.model_copy(update={"auto_sega": False}).model_dump(
            mode="json") | {"auto_sega": True})  # even with SEGA on for the course, one activity never goes there
        scheduled_grading.arm(sess, course, runs, {activity.cmid for activity in plan.writable})
        sess.commit()
        run = sess.exec(select(ScheduledGradingRun).where(ScheduledGradingRun.course_id == course.id)).one()
    events, seen = [], {}
    monkeypatch.setattr(credentials, "resolve_for_professor",
                        lambda *args, **kwargs: SimpleNamespace(username="fixture", password="fixture"))

    def grade(engine_, job_id, professor_, course_, rows, states, identity, note, import_grades, draft_options):
        seen.update(rows=[row["activity"].moodle_cmid for row in rows], options=draft_options)
        events.append("grading")
        return {"ok": True, "activities": {"1": {"state": "moodle_captured"}}}

    monkeypatch.setattr(scheduled_grading.automatic, "run", grade)
    monkeypatch.setattr(routes_course, "_gradebook_work",
                        lambda job, owner, course_id, selected, **kwargs: events.append("capture") or
                        {"ok": True, "matched_activity_ids": selected})
    monkeypatch.setattr(routes_partial, "_persist", lambda *args, **kwargs: events.append("totals"))
    monkeypatch.setattr(sega_writer, "save_scheduled", lambda *args, **kwargs: events.append("sega"))
    result = scheduled_grading._result_for_run(0, run.id)
    assert result["ok"] and events == ["grading", "capture"]  # no period totals, no SEGA
    assert seen["rows"] == [21]
    (options,) = seen["options"].values()
    close = scheduled_grading._utc(schedule.windows["PARCIAL 2"].closes)
    assert options == {"submission_interval": (None, close)}  # the work sent by its close, graded later
    assert run.due_at == scheduled_grading._utc(later)


# ── the chat ─────────────────────────────────────────────────────────────────

def test_the_chat_grades_one_activity_when_it_closes_without_a_second_confirmation(my_course, sign_in, monkeypatch):
    client, _, course, job, csrf, launched = _scheduling_chat(
        my_course, sign_in, monkeypatch, {"grading_schedule": {"periods": [], "activities": [{"activity": "21"}]}})
    result = job["result"]
    text, dates = result["answer"]["text"], result["dates"]
    assert "- **Second essay**, graded on its own: off → when it closes" in text
    assert "MUS+AI would grade on its own:" in text and re.search(r"- Second essay: on \w{3} \d+ \w{3} 2096", text)
    assert "Then saved to SEGA" not in text and dates["graded_activities"] == ["21"]
    assert not dates["sega_schedule"] and dates["approval"]
    assert "Second essay graded on its own close" in result["proposal"]["memo"]
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply", data={"csrf": csrf},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    saved = _saved(course)
    assert saved.scheduled_grading and saved.grading_periods == [] and not saved.auto_sega
    assert saved.graded_activities == {"21": editor.ActivityGrading(period="PARCIAL 2")}
    seen = {}
    real = routes_dates.templates.TemplateResponse
    monkeypatch.setattr(routes_dates.templates, "TemplateResponse",
                        lambda request, name, context, **kw: seen.update(context) or real(request, name, context, **kw))
    client.get(f"/courses/{course.id}/cronograma")
    assert seen["graded_activities"] == [{"name": "Second essay", "at": "close"}] and seen["grading_periods"] == []


def test_the_chat_refuses_an_activity_mus_ai_cannot_grade_on_its_own(my_course, sign_in, monkeypatch):
    from musai.models import Activity

    monkeypatch.setattr(scheduled_grading, "protected_activity_ids", lambda sess, course_id: {
        activity.id for activity in sess.exec(select(Activity).where(Activity.moodle_cmid == 21))})
    _, _, course, job, _, _ = _scheduling_chat(
        my_course, sign_in, monkeypatch, {"grading_schedule": {"periods": [], "activities": [{"activity": "21"}]}})
    result = job["result"]
    assert "MUS+AI can't grade Second essay on its own" in result["answer"]["text"]
    assert "dates" not in result and not _saved(course).scheduled_grading


# ── a new close that passes a set grading time (Codex's review of 6C) ─────────

def test_a_close_moved_past_a_set_grading_time_is_flagged():
    plan = _activities([{"activity": "21", "at": "2027-04-09 18:00"}, {"activity": "11"}])
    assert editor.overtaken(plan, DATED) == []
    window = plan.windows["PARCIAL 2"]
    later = window.model_copy(update={"closes": datetime(2027, 4, 10, 23, 59)})
    moved = plan.model_copy(update={"windows": plan.windows | {"PARCIAL 2": later}})
    assert editor.overtaken(moved, DATED) == ["21"]  # the essay graded at its close follows it
    # The activity's own close counts when it has one.
    own = editor.ActivityDates(period="PARCIAL 2", opens=window.opens, closes=datetime(2027, 4, 10, 8))
    assert editor.overtaken(plan.model_copy(update={"activities": {"21": own}}), DATED) == ["21"]
    assert editor.overtaken(moved.model_copy(update={"scheduled_grading": False}), DATED) == []


def _graded_later(my_course, sign_in, monkeypatch, edits):
    """Codex's case: Second essay graded on its own a day after Parcial 2 closes, then a date change."""
    from musai import scheduled_work
    from tests.test_content_assistant import wait
    from tests.test_course_dates_chat import _fake
    from tests.test_course_questions import REAL_ROUTE
    from tests.test_scheduling_chat import _applied_plan
    from musai.assistant import course_reader
    from musai.web import routes_content

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(scheduled_work, "enabled", lambda sess=None: True)
    client, professor, course = _two_periods(my_course, sign_in)
    _applied_plan(course)
    at = _second_close() + timedelta(hours=18)
    with Session(engine, expire_on_commit=False) as sess:
        definitions, _ = editor.definitions(sess, course)
        saved = editor.load(sess, course, definitions)
        graded = editor.Schedule.model_validate(saved.model_dump() | {
            "scheduled_grading": True, "grading_periods": [],
            "graded_activities": {"21": {"period": "PARCIAL 2", "at": at}}})
        store.save_settings(sess, course.id, date_editor=graded.model_dump(mode="json"))
        sess.commit()
    _fake(monkeypatch, edits)
    csrf = routes_content._csrf(professor.id, course.id)
    client.post(f"/courses/{course.id}/content-assistant/propose",
                data={"prompt": "Give Parcial 2 two more days", "csrf": csrf})
    return client, course, wait(professor.email), at


def test_the_chat_asks_again_when_new_dates_pass_a_set_grading_time(my_course, sign_in, monkeypatch):
    _, course, job, at = _graded_later(my_course, sign_in, monkeypatch,
                                       {"periods": [{"period": "PARCIAL 2", "extend_days": 2}]})
    result = job["result"]
    assert "The new dates would close Second essay after the time set to grade it on its own" in result["answer"]["text"]
    assert "dates" not in result
    assert _saved(course).graded_activities["21"].at == at  # nothing saved


def test_the_chat_takes_new_dates_with_a_new_grading_time(my_course, sign_in, monkeypatch):
    _, course, job, at = _graded_later(my_course, sign_in, monkeypatch, {
        "periods": [{"period": "PARCIAL 2", "extend_days": 2}],
        "grading_schedule": {"periods": [], "activities": [{"activity": "21"}]}})
    dates = job["result"]["dates"]
    assert dates["approval"] and dates["graded_activities"] == ["21"]


def test_the_dates_page_refuses_a_close_that_passes_a_set_grading_time(my_course, sign_in, monkeypatch):
    from tests.test_activity_dates import _fields

    client, course, _, at = _graded_later(my_course, sign_in, monkeypatch,
                                          {"periods": [{"period": "PARCIAL 2", "extend_days": 2}]})
    fields = _fields(client.get(f"/courses/{course.id}/cronograma").text)
    closes = datetime.fromisoformat(fields["period_PARCIAL 2_closes"]) + timedelta(days=2)
    page = client.post(f"/courses/{course.id}/cronograma/editor", data={
        **fields, "period_PARCIAL 2_closes": closes.strftime("%Y-%m-%dT%H:%M"), "action": "preview"}).text
    assert "so it would never be graded" in page
    same = client.post(f"/courses/{course.id}/cronograma/editor", data={**fields, "action": "preview"}).text
    assert "so it would never be graded" not in same
    assert _saved(course).graded_activities["21"].at == at
