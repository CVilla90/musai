"""With no saved date plan, dates start from what Moodle holds now (the owner's decision, December 19, 2026).

Live on 1-LED-A that day, "make the make-up exam close a day earlier" would also have moved 30
activities in other periods to MUS+AI's suggested calendar. These tests pin the fix: each activity's
dates are read from its Moodle form, the plan starts from them, and only real changes are written.
"""
from datetime import datetime, timedelta

from sqlmodel import Session

from musai.assistant import course_dates
from musai.coursedates import current as moodle_dates
from musai.coursedates import editor, store
from musai.coursedates.plan import PLANNED, SKIPPED
from musai.db import engine
import musai.web.app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_content
from tests.test_course_dates_chat import _dated_chat

ASSIGN_MINUTES = list(range(0, 60, 5))  # an assignment's minute menu steps by 5 (measured 2026-08-07)


def _raw(when, *, minutes=None, enabled=True):
    if when is None:
        return {"enabled": False, "has_toggle": True, "day": 1, "month": 1, "year": 2026, "hour": 0, "minute": 0,
                "opts": {"hour": list(range(24)), "minute": minutes or list(range(60))}}
    return {"enabled": enabled, "has_toggle": True, "day": when.day, "month": when.month, "year": when.year,
            "hour": when.hour, "minute": when.minute,
            "opts": {"hour": list(range(24)), "minute": minutes or list(range(60))}}


def _readings(*, essay_due=datetime(2026, 9, 13, 23, 55)):
    """The `_course` fixture's two activities: an essay (assign, cmid 11) and the first exam (quiz, cmid 12)."""
    return {
        "11": {"modname": "assign", "fields": {
            "allowsubmissionsfromdate": _raw(datetime(2026, 8, 10), minutes=ASSIGN_MINUTES),
            "duedate": _raw(essay_due, minutes=ASSIGN_MINUTES),
            "cutoffdate": _raw(None, minutes=ASSIGN_MINUTES), "gradingduedate": _raw(None, minutes=ASSIGN_MINUTES)}},
        "12": {"modname": "quiz", "fields": {"timeopen": _raw(datetime(2026, 9, 12, 8, 0)),
                                             "timeclose": _raw(datetime(2026, 9, 13, 23, 59))}},
    }


def _course_with_readings(my_course, sign_in, readings=None):
    from tests.test_dates_editor import _course

    client, professor, course, _ = _course(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        moodle_dates.save(sess, course, _readings() if readings is None else readings)
    return client, professor, course


def test_the_plan_starts_from_the_dates_moodle_holds(my_course, sign_in):
    _, _, course = _course_with_readings(my_course, sign_in)
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        plan, source = editor.load_with_source(sess, course, terms)
    assert source == "moodle"
    first = plan.windows["PARCIAL 1"]
    # The essay holds 10 Aug → 13 Sep 23:55, the exam 12 Sep 08:00 → 23:59: the window holds both.
    assert (first.opens, first.closes) == (datetime(2026, 8, 10), datetime(2026, 9, 13, 23, 59))
    assert (first.exam_opens, first.exam_closes) == (datetime(2026, 9, 12, 8, 0), datetime(2026, 9, 13, 23, 59))
    # Special exams nobody dated go after the course, never inside it.
    assert plan.windows["EXTRAORDINARIO"].opens.date() > plan.ends


def test_nothing_is_written_where_moodle_already_holds_the_plan(my_course, sign_in):
    _, _, course = _course_with_readings(my_course, sign_in)
    with Session(engine) as sess:
        terms, keys = editor.definitions(sess, course)
        plan = editor.load(sess, course, terms)
        preview, _, has_inventory = editor.preview(sess, course, plan, keys)
    assert has_inventory and preview.writable == []
    assert {item.cmid: (item.status, item.note) for item in preview.activities} == {
        "11": (SKIPPED, moodle_dates.ALREADY_SET), "12": (SKIPPED, moodle_dates.ALREADY_SET)}


def test_a_real_change_is_written_and_sealed_with_the_dates_it_was_read_with(my_course, sign_in):
    _, _, course = _course_with_readings(my_course, sign_in)
    with Session(engine) as sess:
        terms, keys = editor.definitions(sess, course)
        plan = editor.load(sess, course, terms)
        draft = course_dates.plan_date_change(plan, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]}, terms)
        preview, _, _ = editor.preview(sess, course, draft, keys)
    by_cmid = {item.cmid: item for item in preview.activities}
    assert by_cmid["11"].status == PLANNED and by_cmid["12"].status == PLANNED
    assert by_cmid["11"].expected_dates == {"allowsubmissionsfromdate": (datetime(2026, 8, 10),),
                                            "duedate": (datetime(2026, 9, 13, 23, 55),)}


def test_an_activity_with_its_own_dates_keeps_them_and_moves_with_its_period(my_course, sign_in):
    """The owner, December 19: moving a period moves each activity by the same amount, so one with
    its own dates keeps its difference instead of taking the period's."""
    _, _, course = _course_with_readings(my_course, sign_in, _readings(essay_due=datetime(2026, 9, 1, 12, 0)))
    with Session(engine) as sess:
        terms, keys = editor.definitions(sess, course)
        plan = editor.load(sess, course, terms)
        assert plan.activities["11"].closes == datetime(2026, 9, 1, 12, 0)
        assert "12" not in plan.activities  # the exam holds its window's dates
        assert editor.preview(sess, course, plan, keys)[0].writable == []
        moved = course_dates.plan_date_change(plan, {"periods": [{"period": "PARCIAL 1", "move_days": 1}]}, terms)
        preview, _, _ = editor.preview(sess, course, moved, keys)
    changes = {item.cmid: {c.field: c.when for c in item.changes} for item in preview.writable}
    assert changes["11"] == {"allowsubmissionsfromdate": datetime(2026, 8, 11),
                             "duedate": datetime(2026, 9, 2, 12, 0)}
    assert changes["12"] == {"timeopen": datetime(2026, 9, 13, 8, 0), "timeclose": datetime(2026, 9, 14, 23, 59)}


def test_the_chat_reads_moodle_first_and_can_confirm_a_change_that_stays_in_its_period(my_course, sign_in,
                                                                                         monkeypatch):
    reads = []

    def refresh(professor, course, *, on_step):
        on_step(moodle_dates.READING)
        reads.append(course.id)
        with Session(engine, expire_on_commit=False) as sess:
            moodle_dates.save(sess, course, _readings())

    monkeypatch.setattr(moodle_dates, "refresh", refresh)
    client, professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]}, saved_plan=False)
    result = job["result"]
    assert reads == [course.id] and moodle_dates.READING in [step["msg"] for step in result["steps"]]
    dates = result["dates"]
    assert dates["source"] == "moodle" and not dates["saved_plan"] and dates["others"] == 0
    assert dates["writable"] == 2 and dates["approval"] and result["answer"]["applicable"]
    assert "These dates start from the ones Moodle holds now (read " in result["answer"]["text"]
    assert "suggests" not in result["answer"]["text"]

    # A fresh reading is not read again.
    read_at, error = course_dates._read_moodle_first(professor, course, lambda message: None)
    assert reads == [course.id] and read_at and not error

    # Confirming starts the Dates job and saves the plan, which is the plan from then on.
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply", data={"csrf": csrf},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        plan, source = editor.load_with_source(sess, course, terms)
    assert source == "saved" and plan.windows["PARCIAL 1"].closes == datetime(2026, 9, 15, 23, 59)


def test_when_moodle_cannot_be_read_the_card_says_so_and_stays_on_the_dates_page(my_course, sign_in, monkeypatch):
    monkeypatch.setattr(moodle_dates, "refresh", lambda professor, course, *, on_step: "Moodle could not be read. "
                                                                                       "Try again in a moment.")
    _, _, _, job, _, _ = _dated_chat(my_course, sign_in, monkeypatch,
                                     {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]}, saved_plan=False)
    result = job["result"]
    assert result["dates"]["source"] == "suggested" and not result["dates"]["approval"]
    text = result["answer"]["text"]
    assert "start from the plan MUS+AI suggests" in text and "Moodle could not be read" in text


def test_the_readings_take_the_dates_just_written(my_course, sign_in):
    _, _, course = _course_with_readings(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        terms, keys = editor.definitions(sess, course)
        draft = course_dates.plan_date_change(editor.load(sess, course, terms),
                                              {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]}, terms)
        preview, _, _ = editor.preview(sess, course, draft, keys)
        moodle_dates.record_written(sess, course, preview, {"11"})
        fields = moodle_dates.stored(sess, course)["activities"]["11"]["fields"]
    # 23:59 on a five-minute menu is 23:55, as the writer stores it.
    assert moodle_dates._when(fields["duedate"]) == datetime(2026, 9, 15, 23, 55)
    assert moodle_dates._when(fields["allowsubmissionsfromdate"]) == datetime(2026, 8, 10)


def test_a_stale_or_foreign_reading_is_not_used(my_course, sign_in):
    _, _, course = _course_with_readings(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        data = moodle_dates.stored(sess, course)
        assert moodle_dates.is_fresh(data)
        assert not moodle_dates.is_fresh(data, now=datetime.utcnow() + moodle_dates.FRESH_FOR + timedelta(minutes=1))
        store.save_settings(sess, course.id, moodle_dates={**data, "idc": "999"})
        assert moodle_dates.stored(sess, course) is None
        terms, _ = editor.definitions(sess, course)
        assert editor.load_with_source(sess, course, terms)[1] == "suggested"


def test_the_reading_targets_are_the_mapped_dated_activities(my_course, sign_in):
    _, _, course = _course_with_readings(my_course, sign_in)
    with Session(engine) as sess:
        assert moodle_dates.targets(sess, course) == [{"cmid": "11", "modname": "assign"},
                                                      {"cmid": "12", "modname": "quiz"}]
    assert routes_content  # imported for the app's routes


def test_a_dates_job_that_saves_nothing_puts_the_previous_plan_back(my_course, sign_in, monkeypatch):
    """Live, December 19: all 20 saves failed, Moodle kept its dates, and the plan already said they moved."""
    from musai.automation import credentials
    from musai.coursedates import apply
    from musai.coursedates.plan import ActivityPlan, CoursePlan, FieldChange
    from musai.moodle_spaces import course_host
    from musai.web import routes_dates

    _, professor, course = _course_with_readings(my_course, sign_in)
    plan = CoursePlan(idc="117", activities=[ActivityPlan(
        cmid="11", modname="assign", name="Short essay", section=8, tab_label="", status=PLANNED,
        changes=[FieldChange("duedate", True, datetime(2026, 9, 20, 23, 55))])])
    with Session(engine) as sess:
        store.save_settings(sess, course.id, date_editor={"new": "plan"})
    monkeypatch.setattr(credentials, "resolve_for_professor", lambda *args, **kwargs: object())
    monkeypatch.setattr(routes_dates.jobs, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(apply, "apply_plan", lambda **kwargs: {"ok": False, "failures": [{"cmid": "11"}]})
    routes_dates._apply_editor(1, professor.id, course.id, ("117", course_host(course)), plan, {}, previous_plan=None)
    with Session(engine) as sess:
        assert store.load(sess, course)["date_editor"] is None
        # The readings keep what Moodle still holds.
        fields = moodle_dates.stored(sess, course)["activities"]["11"]["fields"]
        assert moodle_dates._when(fields["duedate"]) == datetime(2026, 9, 13, 23, 55)
    # One verified write keeps the new plan and moves the reading.
    monkeypatch.setattr(apply, "apply_plan", lambda **kwargs: {"ok": True, "failures": []})
    with Session(engine) as sess:
        store.save_settings(sess, course.id, date_editor={"new": "plan"})
    routes_dates._apply_editor(1, professor.id, course.id, ("117", course_host(course)), plan, {}, previous_plan=None)
    with Session(engine) as sess:
        assert store.load(sess, course)["date_editor"] == {"new": "plan"}
        fields = moodle_dates.stored(sess, course)["activities"]["11"]["fields"]
        assert moodle_dates._when(fields["duedate"]) == datetime(2026, 9, 20, 23, 55)
