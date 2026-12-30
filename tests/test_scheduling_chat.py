"""Task 23 step 6: grading scheduled from the chat (the owner, December 20, 2026).

"Grade Parcial 2 when it closes", "and save it to SEGA", "stop grading Parcial 1 on its own": the date
planner sets which periods MUS+AI grades on its own when they close, and whether it then saves to SEGA
(saved, never confirmed). The card lists each run; the Dates page's seal and job apply it, as for a
date change. Saving to SEGA with no one watching needs the card's second, distinct confirmation.
"""
import json
import re
from datetime import datetime

import pytest
from sqlmodel import Session, select

from musai.assistant import course_dates, course_reader
from musai.coursedates import editor, scheduled_grading, store
from musai.db import engine
from musai.models import Activity, Partial
import musai.web.app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_content, routes_dates
from tests.test_content_assistant import wait
from tests.test_course_dates_chat import DEFINITIONS, _fake, _plan
from tests.test_course_questions import REAL_ROUTE


# ── the planner ──────────────────────────────────────────────────────────────

def _graded(periods, **more):
    return course_dates.plan_date_change(_plan(), {"grading_schedule": {"periods": periods, **more}}, DEFINITIONS)


def test_the_planner_sets_which_periods_are_graded_on_their_own():
    one = _graded(["PARCIAL 2"])
    assert one.scheduled_grading and one.grading_periods == ["PARCIAL 2"] and not one.auto_sega
    assert one.windows == _plan().windows  # dates untouched
    with_sega = _graded(["PARCIAL 2", "PARCIAL 1"], sega=True)
    assert with_sega.grading_periods == ["PARCIAL 1", "PARCIAL 2"] and with_sega.auto_sega  # in plan order
    every = _graded(["PARCIAL 1", "PARCIAL 2", "EXAMEN FINAL ORDINARIO"], sega=True)
    assert every.scheduled_grading and every.grading_periods is None and every.auto_sega
    off = course_dates.plan_date_change(every, {"grading_schedule": {"periods": [], "sega": True}}, DEFINITIONS)
    assert not off.scheduled_grading and not off.auto_sega and off.grading_periods is None
    # SEGA keeps its setting when the request says nothing about it.
    kept = course_dates.plan_date_change(with_sega, {"grading_schedule": {"periods": ["PARCIAL 1"]}}, DEFINITIONS)
    assert kept.auto_sega and kept.grading_periods == ["PARCIAL 1"]

    change = course_dates.grading_change(one, with_sega, DEFINITIONS)
    assert change == {"before": ["Partial 2"], "after": ["Partial 1", "Partial 2"], "sega": [False, True],
                      "keys": ["PARCIAL 1", "PARCIAL 2"], "activities": [], "graded": []}
    assert course_dates.grading_change(_plan(), _plan(), DEFINITIONS) is None
    assert course_dates.covered(every, DEFINITIONS) == ["PARCIAL 1", "PARCIAL 2", "EXAMEN FINAL ORDINARIO"]


@pytest.mark.parametrize("change", [
    {"periods": ["PARCIAL 9"]}, {"periods": ["PARCIAL 1", "PARCIAL 1"]}, {"periods": "PARCIAL 1"},
    {"periods": ["PARCIAL 1"], "sega": "yes"}, {"periods": ["PARCIAL 1"], "when": "tomorrow"}, "on",
])
def test_a_wrong_grading_schedule_is_refused(change):
    with pytest.raises(editor.DateError):
        course_dates.plan_date_change(_plan(), {"grading_schedule": change}, DEFINITIONS)


def test_the_plan_refuses_unknown_or_empty_grading_periods():
    data = _plan().model_dump() | {"scheduled_grading": True}
    for periods in (["PARCIAL 9"], [], ["PARCIAL 1", "PARCIAL 1"]):
        with pytest.raises(ValueError, match="Choose grading periods"):
            editor.Schedule.model_validate(data | {"grading_periods": periods})


def test_the_dates_page_keeps_the_chats_choice_and_never_widens_it():
    chosen = _graded(["PARCIAL 2"], sega=True)
    # The page's form knows one switch: with it still on, the periods chosen in the chat stay chosen.
    page_on = _plan().model_copy(update={"scheduled_grading": True, "auto_sega": True})
    assert editor.carry(chosen, page_on).grading_periods == ["PARCIAL 2"]
    # Switched off on the page, the choice goes with it.
    page_off = _plan()
    assert editor.carry(chosen, page_off).grading_periods is None
    # A chosen period the new plan no longer has turns scheduled grading off, never on for every period.
    gone = page_on.model_copy(update={"windows": {key: window for key, window in page_on.windows.items()
                                                  if key != "PARCIAL 2"}})
    left = editor.carry(chosen, gone)
    assert not left.scheduled_grading and not left.auto_sega and left.grading_periods is None


def test_a_chosen_period_the_course_no_longer_has_is_dropped_never_widened():
    chosen = _graded(["PARCIAL 1", "PARCIAL 2"]).model_copy(update={"windows": {
        key: window for key, window in _plan().windows.items() if key != "PARCIAL 2"}})
    assert editor.kept_grading(chosen).grading_periods == ["PARCIAL 1"]
    alone = _graded(["PARCIAL 2"]).model_copy(update={"windows": {
        key: window for key, window in _plan().windows.items() if key != "PARCIAL 2"}})
    left = editor.kept_grading(alone)
    assert not left.scheduled_grading and left.grading_periods is None
    assert editor.kept_grading(_plan()) == _plan()


def test_while_scheduled_work_is_off_the_plan_schedules_no_period(monkeypatch):
    from musai import scheduled_work

    monkeypatch.setattr(scheduled_work, "enabled", lambda sess=None: False)
    stripped = editor.within_scheduled_work(None, _graded(["PARCIAL 2"], sega=True))
    assert not stripped.scheduled_grading and not stripped.auto_sega and stripped.grading_periods is None


def test_the_planner_is_told_what_is_scheduled_now(monkeypatch):
    from musai.ai import gemini

    seen = {}
    monkeypatch.setattr(gemini, "generate", lambda **kw: seen.update(kw) or gemini.AiResult(ok=True, text="{}", calls=1))
    course_dates.interpret(prompt="califica el parcial 2 cuando cierre", current=_graded(["PARCIAL 2"], sega=True),
                           definitions=DEFINITIONS, conversation=[])
    assert json.loads(seen["contents"])["plan"]["scheduled_grading"] == {"periods": ["PARCIAL 2"], "sega": True,
                                                                          "activities": []}
    schedule = seen["response_schema"]["properties"]["grading_schedule"]
    assert schedule["properties"]["periods"]["items"]["enum"] == [item["key"] for item in DEFINITIONS]
    assert "grading_schedule" in seen["system"] and "never confirmed" in seen["system"]


# ── the runs ─────────────────────────────────────────────────────────────────

FORM = {"starts": "2096-09-01", "ends": "2096-12-14", "term": "semester", "exam_days": "7", "suggest_exams": "yes"}


def _two_periods(my_course, sign_in):
    """The Dates editor's course (Parcial 1: an essay and an exam), plus a Parcial 2 with one assignment."""
    from tests.test_dates_editor import _course

    client, professor, course, _ = _course(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        second = Partial(course_id=course.id, name="Parcial 2", sega_evaluacion="PARCIAL 2")
        sess.add(second)
        sess.flush()
        sess.add(Activity(course_id=course.id, partial_id=second.id, name="Second essay", category="general",
                          moodle_modname="assign", moodle_cmid=21))
        store.save_snapshot(sess, course.id, {
            "moodle_host": "virtual3.uach.mx", "idc": "117",
            "sections": [{"section": 8, "name": "Different week", "activities": [
                {"cmid": "11", "modname": "assign", "name": "Short essay"},
                {"cmid": "12", "modname": "quiz", "name": "First exam"},
                {"cmid": "21", "modname": "assign", "name": "Second essay"},
            ]}],
        })
        sess.commit()
    return client, professor, course


def test_runs_are_planned_only_for_the_chosen_periods(my_course, sign_in):
    _, _, course = _two_periods(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        definitions, keys = editor.definitions(sess, course)
        every = editor.parse(FORM | {"scheduled_grading": "yes"}, definitions)
        plan, late, _ = editor.preview(sess, course, every, keys)
        all_runs = scheduled_grading.planned_runs(sess, course, every, keys, plan, late)
        only = every.model_copy(update={"grading_periods": ["PARCIAL 2"]})
        some_runs = scheduled_grading.planned_runs(sess, course, only, keys, plan, late)
    period_of = {partial_id: key for partial_id, key in keys.items()}
    assert {period_of[run["partial_id"]] for run in all_runs} >= {"PARCIAL 1", "PARCIAL 2"}
    assert {period_of[run["partial_id"]] for run in some_runs} == {"PARCIAL 2"}


# ── the chat ─────────────────────────────────────────────────────────────────

def _applied_plan(course):
    """A saved plan that Moodle already holds: confirming a schedule-only change writes no dates."""
    from musai.coursedates import current as moodle_dates
    from tests.test_dates_from_moodle import ASSIGN_MINUTES, _raw, _readings

    with Session(engine, expire_on_commit=False) as sess:
        definitions, keys = editor.definitions(sess, course)
        moodle_dates.save(sess, course, _readings() | {"21": {"modname": "assign", "fields": {
            "allowsubmissionsfromdate": _raw(datetime(2026, 8, 10), minutes=ASSIGN_MINUTES),
            "duedate": _raw(datetime(2026, 9, 13, 23, 55), minutes=ASSIGN_MINUTES),
            "cutoffdate": _raw(None, minutes=ASSIGN_MINUTES), "gradingduedate": _raw(None, minutes=ASSIGN_MINUTES)}}})
        schedule = editor.parse(FORM, definitions)
        store.save_settings(sess, course.id, date_editor=schedule.model_dump(mode="json"))
        preview, _, _ = editor.preview(sess, course, schedule, keys)
        moodle_dates.record_written(sess, course, preview, {str(item.cmid) for item in preview.writable})
        sess.commit()
        after, _, _ = editor.preview(sess, course, schedule, keys)
    assert after.writable == []


def _scheduling_chat(my_course, sign_in, monkeypatch, edits, *, switch=True):
    from musai import scheduled_work

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(scheduled_work, "enabled", lambda sess=None: switch)
    client, professor, course = _two_periods(my_course, sign_in)
    _applied_plan(course)
    _fake(monkeypatch, edits)
    csrf = routes_content._csrf(professor.id, course.id)
    client.post(f"/courses/{course.id}/content-assistant/propose",
                data={"prompt": "Grade Parcial 2 when it closes and save it to SEGA", "csrf": csrf})
    job = wait(professor.email)
    launched = []
    monkeypatch.setattr(routes_dates.jobs, "launch", lambda job_id, *args, **kwargs: launched.append(job_id))
    return client, professor, course, job, csrf, launched


def _saved(course):
    with Session(engine) as sess:
        definitions, _ = editor.definitions(sess, course)
        return editor.load(sess, course, definitions)


def test_the_chat_schedules_one_period_with_sega_after_a_second_confirmation(my_course, sign_in, monkeypatch):
    client, professor, course, job, csrf, launched = _scheduling_chat(
        my_course, sign_in, monkeypatch, {"grading_schedule": {"periods": ["PARCIAL 2"], "sega": True}})
    result = job["result"]
    text, dates = result["answer"]["text"], result["dates"]
    assert "- **Scheduled grading**: off → Partial 2" in text and "- **Then saved to SEGA**: no → yes" in text
    assert "MUS+AI would grade on its own:" in text and re.search(r"- Partial 2: on \w{3} \d+ \w{3} 2096", text) and "then saved to SEGA" in text
    assert "Partial 1:" not in text and "never confirmed" in text
    assert "students also get MUS+AI's comment, and you won't see it first" in text and "whole group" not in text
    assert dates["grading"] == ["PARCIAL 2"] and dates["sega_schedule"] and dates["approval"]
    assert "scheduled grading Partial 2 then SEGA" in result["proposal"]["memo"]

    apply = f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply"
    refused = client.post(apply, data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-dates-refused" in refused.text and "save these grades to SEGA on its own" in refused.text
    assert not launched and not _saved(course).scheduled_grading
    done = client.post(apply, data={"csrf": csrf, "confirm_sega_schedule": "yes"}, headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    saved = _saved(course)
    assert saved.scheduled_grading and saved.auto_sega and saved.grading_periods == ["PARCIAL 2"]
    # The Dates page gets the chosen periods, so its one switch is not read as every period.
    seen = {}
    real = routes_dates.templates.TemplateResponse
    monkeypatch.setattr(routes_dates.templates, "TemplateResponse",
                        lambda request, name, context, **kw: seen.update(context) or real(request, name, context, **kw))
    client.get(f"/courses/{course.id}/cronograma")
    assert seen["grading_periods"] == ["Partial 2"] and seen["grading_some"]


def test_grading_without_sega_needs_no_second_confirmation(my_course, sign_in, monkeypatch):
    client, _, course, job, csrf, launched = _scheduling_chat(
        my_course, sign_in, monkeypatch, {"grading_schedule": {"periods": ["PARCIAL 1", "PARCIAL 2"]}})
    dates = job["result"]["dates"]
    assert not dates["sega_schedule"] and dates["approval"]
    assert "Then saved to SEGA" not in job["result"]["answer"]["text"]
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply", data={"csrf": csrf},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    assert _saved(course).grading_periods == ["PARCIAL 1", "PARCIAL 2"]


def test_with_scheduled_work_off_the_chat_says_so_and_schedules_nothing(my_course, sign_in, monkeypatch):
    _, _, course, job, _, _ = _scheduling_chat(
        my_course, sign_in, monkeypatch, {"grading_schedule": {"periods": ["PARCIAL 2"], "sega": True}}, switch=False)
    result = job["result"]
    assert "Scheduled work is off in MUS+AI" in result["answer"]["text"]
    assert "dates" not in result and not _saved(course).scheduled_grading
