"""Each activity keeps its own dates (the owner, December 19, 2026).

Moving a period moves each of its activities by the same amount instead of giving them all the
period's dates, and one activity's dates can change on their own, from the chat, through the same
card, approval and read-back as a period. Also here: the Dates page says where its plan started and
reads Moodle on demand, and a Dates job that verifies nothing puts the plan and runs back.
"""
from datetime import datetime, timedelta
from html.parser import HTMLParser

import pytest
from sqlmodel import Session

from musai import jobs
from musai.assistant import course_dates
from musai.coursedates import current as moodle_dates
from musai.coursedates import editor, store
from musai.coursedates.plan import PLANNED
from musai.db import engine
from musai.models import ScheduledGradingRun
import musai.web.app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_dates
from tests.test_course_dates_chat import _dated_chat
from tests.test_dates_from_moodle import _course_with_readings, _readings

OUTLIER = datetime(2026, 9, 1, 12, 0)  # the essay's due date, apart from Partial 1's close (13 Sep 23:59)


def _plan(my_course, sign_in, readings=None):
    client, professor, course = _course_with_readings(my_course, sign_in, readings or _readings(essay_due=OUTLIER))
    with Session(engine) as sess:
        terms, keys = editor.definitions(sess, course)
        plan = editor.load(sess, course, terms)
        dated = editor.dated_activities(sess, course, keys)
    return client, professor, course, terms, keys, plan, dated


def _writes(course, keys, schedule):
    with Session(engine) as sess:
        preview, _, _ = editor.preview(sess, course, schedule, keys)
    return {item.cmid: {c.field: c.when for c in item.changes} for item in preview.writable}


# ── moving a period ───────────────────────────────────────────────────────────

def test_an_activity_inside_a_shortened_period_stays_inside_and_one_on_its_edge_follows(my_course, sign_in):
    _, _, course, terms, keys, plan, _ = _plan(my_course, sign_in)
    # Extending the close leaves the essay (due 1 Sep, inside the period) where it is.
    longer = course_dates.plan_date_change(plan, {"periods": [{"period": "PARCIAL 1", "extend_days": 2}]}, terms)
    assert longer.activities["11"].closes == OUTLIER and "11" not in _writes(course, keys, longer)
    # Closing the period before the essay's due date pulls it in to the new close.
    shorter = course_dates.plan_date_change(
        plan, {"periods": [{"period": "PARCIAL 1", "closes": "2026-08-31 23:59"}]}, terms)
    assert shorter.activities["11"].closes == datetime(2026, 8, 31, 23, 59)
    assert _writes(course, keys, shorter)["11"]["duedate"] == datetime(2026, 8, 31, 23, 59)
    # Its opening was on the period's opening, so it follows a later opening.
    later = course_dates.plan_date_change(plan, {"periods": [{"period": "PARCIAL 1", "opens": "2026-08-12 00:00"}]},
                                          terms)
    assert later.activities["11"].opens == datetime(2026, 8, 12)


def test_a_period_change_that_would_close_an_activity_before_it_opens_is_refused(my_course, sign_in):
    _, _, _, terms, _, plan, _ = _plan(my_course, sign_in)
    with pytest.raises(editor.DateError, match="close before it opens"):
        course_dates.plan_date_change(plan, {"periods": [{"period": "PARCIAL 1", "opens": "2026-09-05 00:00"}]}, terms)


def test_moving_the_whole_course_moves_every_activity_by_the_same_amount(my_course, sign_in):
    _, _, course, terms, keys, plan, _ = _plan(my_course, sign_in)
    moved = course_dates.plan_date_change(plan, {"course_move_days": 7}, terms)
    writes = _writes(course, keys, moved)
    assert writes["11"]["duedate"] == OUTLIER + timedelta(days=7)
    assert writes["12"]["timeclose"] == datetime(2026, 9, 20, 23, 59)


def test_a_date_left_off_in_moodle_stays_off(my_course, sign_in):
    readings = _readings()
    readings["12"]["fields"]["timeopen"] = {**readings["12"]["fields"]["timeopen"], "enabled": False}
    _, _, course, terms, keys, plan, _ = _plan(my_course, sign_in, readings)
    assert plan.activities["12"].opens is None
    assert _writes(course, keys, plan) == {}
    moved = course_dates.plan_date_change(plan, {"periods": [{"period": "PARCIAL 1", "move_days": 1}]}, terms)
    with Session(engine) as sess:
        preview, _, _ = editor.preview(sess, course, moved, keys)
    exam = next(item for item in preview.writable if item.cmid == "12")
    assert [(c.field, c.enable, c.when) for c in exam.changes] == [
        ("timeopen", False, None), ("timeclose", True, datetime(2026, 9, 14, 23, 59))]


# ── one activity ─────────────────────────────────────────────────────────────

def test_one_activity_changes_without_its_period(my_course, sign_in):
    _, _, course, terms, keys, plan, dated = _plan(my_course, sign_in, _readings())
    assert dated == {"11": {"period": "PARCIAL 1", "exam": False, "name": "Short essay"},
                     "12": {"period": "PARCIAL 1", "exam": True, "name": "First exam"}}
    moved = course_dates.plan_date_change(plan, {"activities": [{"activity": "11", "move_days": 1}]}, terms, dated)
    assert moved.windows == plan.windows
    # 23:59 on an assignment's five-minute menu is 23:55: the writer snaps it, as before.
    assert _writes(course, keys, moved) == {"11": {"allowsubmissionsfromdate": datetime(2026, 8, 11),
                                                   "duedate": datetime(2026, 9, 14, 23, 59)}}
    exact = course_dates.plan_date_change(plan, {"activities": [{"activity": "12", "closes": "2026-09-14"}]}, terms,
                                          dated)
    assert exact.activities["12"].closes == datetime(2026, 9, 14, 23, 59)
    assert exact.activities["12"].opens == datetime(2026, 9, 12, 8, 0)
    # Back on its period's dates, the activity has no dates of its own any more.
    back = course_dates.plan_date_change(moved, {"activities": [{"activity": "11", "move_days": -1}]}, terms, dated)
    assert "11" not in back.activities


@pytest.mark.parametrize("change, reason", [
    ({"activity": "99", "move_days": 1}, "Choose an activity with dates in this course."),
    ({"activity": "11", "move_days": 400}, "Move dates by at most 120 days"),
    ({"activity": "11", "opens": "2026-09-20 00:00"}, "An activity must close after it opens."),
    ({"activity": "11", "until": "x"}, "could not be read"),
])
def test_a_wrong_activity_change_is_refused(my_course, sign_in, change, reason):
    _, _, _, terms, _, plan, dated = _plan(my_course, sign_in, _readings())
    with pytest.raises(ValueError) as refused:
        course_dates.plan_date_change(plan, {"activities": [change]}, terms, dated)
    assert reason in editor.error_message(refused.value)


def test_the_chat_moves_one_activity_and_can_confirm_it(my_course, sign_in, monkeypatch):
    def refresh(professor, course, *, on_step):
        with Session(engine, expire_on_commit=False) as sess:
            moodle_dates.save(sess, course, _readings())

    monkeypatch.setattr(moodle_dates, "refresh", refresh)
    client, professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"activities": [{"activity": "11", "move_days": 1}]}, saved_plan=False)
    result = job["result"]
    dates = result["dates"]
    assert dates["activities"] == ["11"] and dates["periods"] == []
    assert dates["writable"] == 1 and dates["others"] == 0 and dates["approval"]
    assert "**Short essay**: opens Mon 10 Aug 2026, 00:00 → Tue 11 Aug 2026, 00:00" in result["answer"]["text"]
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply", data={"csrf": csrf},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        saved = editor.load(sess, course, terms)
    assert saved.activities["11"].opens == datetime(2026, 8, 11)


def test_the_planner_sees_activity_names_and_ids_but_no_dates_or_students(my_course, sign_in, monkeypatch):
    from musai.ai import gemini

    seen = {}

    def generate(**kwargs):
        seen.update(kwargs)
        return gemini.AiResult(ok=True, text="{}", calls=1)

    monkeypatch.setattr(gemini, "generate", generate)
    _, _, _, terms, _, plan, dated = _plan(my_course, sign_in, _readings())
    course_dates.interpret(prompt="move the essay a day", current=plan, definitions=terms, conversation=[],
                           dated=dated)
    import json

    sent = json.loads(seen["contents"])["plan"]["activities"]
    assert sent == [{"id": "11", "name": "Short essay", "period": "PARCIAL 1"},
                    {"id": "12", "name": "First exam", "period": "PARCIAL 1"}]
    item = seen["response_schema"]["properties"]["activities"]["items"]
    assert item["properties"]["activity"]["enum"] == ["11", "12"]


# ── every activity, and the whole course in one window (the owner, December 20, 2026) ──

WINDOW = {"period": "PARCIAL 1", "opens": "2026-08-17 00:00", "closes": "2026-09-20 23:59"}


def test_every_activity_of_a_period_takes_its_window_except_the_one_named(my_course, sign_in):
    _, _, course, terms, keys, plan, dated = _plan(my_course, sign_in)
    assert plan.activities["11"].closes == OUTLIER
    # Without "every activity", the essay keeps dates of its own, moved with the window.
    kept = course_dates.plan_date_change(plan, {"periods": [WINDOW]}, terms, dated)
    assert kept.activities["11"].closes == OUTLIER + timedelta(days=7)
    edits = {"periods": [WINDOW | {"every_activity": True}]}
    every = course_dates.plan_date_change(plan, edits, terms, dated)
    assert "11" not in every.activities and course_dates.followed(plan, every, edits, terms) == 1
    assert _writes(course, keys, every)["11"]["duedate"] == datetime(2026, 9, 20, 23, 59)
    # "…except the essay from A to B", in the same request: the exception applies after the bulk change.
    edits["activities"] = [{"activity": "11", "opens": "2026-08-20 00:00", "closes": "2026-08-30 23:59"}]
    excepted = course_dates.plan_date_change(plan, edits, terms, dated)
    own = excepted.activities["11"]
    assert (own.opens, own.closes) == (datetime(2026, 8, 20), datetime(2026, 8, 30, 23, 59))
    assert course_dates.followed(plan, excepted, edits, terms) == 0


def test_every_activity_of_the_course_in_one_window(my_course, sign_in):
    _, _, course, terms, keys, plan, dated = _plan(my_course, sign_in)
    short = course_dates.plan_date_change(plan, {"course_window": {"opens": "2026-08-17", "closes": "2026-08-28"}},
                                          terms, dated)
    regular = [term["key"] for term in terms if not term["special"] and term["key"] in plan.windows]
    special = [term["key"] for term in terms if term["special"]]
    assert regular and special
    assert all((short.windows[key].opens, short.windows[key].closes) == (datetime(2026, 8, 17),
                                                                          datetime(2026, 8, 28, 23, 59))
               for key in regular)
    assert all(short.windows[key] == plan.windows[key] for key in special)  # special exams are not included
    assert short.activities == {} and (short.starts, short.ends) == (plan.starts, plan.ends)
    assert _writes(course, keys, short)["11"]["duedate"] == datetime(2026, 8, 28, 23, 59)
    # A window that starts before the course makes the course start earlier; it never shrinks it.
    earlier = course_dates.plan_date_change(
        plan, {"course_window": {"opens": "2026-08-03 07:00", "closes": "2026-08-28 23:59"}}, terms, dated)
    assert earlier.starts == datetime(2026, 8, 3).date() and earlier.ends == plan.ends


@pytest.mark.parametrize("edits, reason", [
    ({"course_window": {"opens": "2026-08-17"}}, "exact first and last day"),
    ({"course_window": {"opens": "2026-08-28", "closes": "2026-08-17"}}, "close after it opens"),
    ({"course_window": {"opens": "2026-08-17", "closes": "2026-08-28", "late": True}}, "could not be read"),
    ({"course_window": "all of it"}, "could not be read"),
    ({"periods": [WINDOW | {"every_activity": "yes"}]}, "could not be read"),
])
def test_a_wrong_bulk_change_is_refused(my_course, sign_in, edits, reason):
    _, _, _, terms, _, plan, dated = _plan(my_course, sign_in)
    with pytest.raises(ValueError) as refused:
        course_dates.plan_date_change(plan, edits, terms, dated)
    assert reason in editor.error_message(refused.value)


def test_the_chat_card_says_activities_take_their_periods_dates_and_confirms(my_course, sign_in, monkeypatch):
    def refresh(professor, course, *, on_step):
        with Session(engine, expire_on_commit=False) as sess:
            moodle_dates.save(sess, course, _readings(essay_due=OUTLIER))

    monkeypatch.setattr(moodle_dates, "refresh", refresh)
    client, professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [WINDOW | {"every_activity": True}]}, saved_plan=False)
    result = job["result"]
    text, dates = result["answer"]["text"], result["dates"]
    assert "Activities with dates of their own that now take their period's dates: 1." in text
    assert "move by the same amount" not in text and dates["approval"] and dates["others"] == 0
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply", data={"csrf": csrf},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        saved = editor.load(sess, course, terms)
    assert "11" not in saved.activities and saved.windows["PARCIAL 1"].closes == datetime(2026, 9, 20, 23, 59)


def test_the_planner_is_told_about_every_activity_and_the_course_window(my_course, sign_in, monkeypatch):
    from musai.ai import gemini

    seen = {}
    monkeypatch.setattr(gemini, "generate", lambda **kw: seen.update(kw) or gemini.AiResult(ok=True, text="{}", calls=1))
    _, _, _, terms, _, plan, dated = _plan(my_course, sign_in)
    course_dates.interpret(prompt="every activity of the course from Monday to Friday", current=plan,
                           definitions=terms, conversation=[], dated=dated)
    props = seen["response_schema"]["properties"]
    assert props["periods"]["items"]["properties"]["every_activity"] == {"type": "BOOLEAN"}
    assert props["course_window"]["required"] == ["opens", "closes"]
    assert "every_activity" in seen["system"] and "course_window" in seen["system"]


# ── the Dates page ───────────────────────────────────────────────────────────

class _Form(HTMLParser):
    """The editor form's fields as a browser would send them."""

    def __init__(self):
        super().__init__()
        self.fields, self._inside, self._select = {}, False, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and (attrs.get("action") or "").endswith("/cronograma/editor"):
            self._inside = True
        if not self._inside or not attrs.get("name") and tag != "option":
            return
        if tag == "input" and attrs.get("type") not in ("submit", "checkbox") or (
                tag == "input" and attrs.get("type") == "checkbox" and "checked" in attrs):
            self.fields[attrs["name"]] = attrs.get("value", "")
        elif tag == "select":
            self._select = attrs["name"]
        elif tag == "option" and self._select and "selected" in attrs:
            self.fields[self._select] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self._inside = False
        if tag == "select":
            self._select = None


# ── taking a date away ────────────────────────────────────────────────────────

@pytest.mark.parametrize("edits, essay, exam", [
    ({"activities": [{"activity": "11", "remove": ["closes"]}]}, (datetime(2026, 8, 10), None), None),
    ({"activities": [{"activity": "11", "remove": ["opens"]}]}, (None, datetime(2026, 9, 13, 23, 59)), None),
    ({"activities": [{"activity": "11", "remove": ["closes", "opens"]}]}, (None, None), None),
    ({"activities": [{"activity": "11", "remove": ["opens"], "closes": "2026-09-20"}]}, (None, datetime(2026, 9, 20, 23, 59)), None),
    ({"activities": [{"activity": "11", "remove": ["opens"]}, {"activity": "11", "closes": "2026-09-20"}]},  # in two items
     (None, datetime(2026, 9, 20, 23, 59)), None),
    # Every activity of the period; one named apart keeps what was said about it.
    ({"periods": [{"period": "PARCIAL 1", "remove": ["closes"]}]}, (datetime(2026, 8, 10), None), (datetime(2026, 9, 12, 8, 0), None)),
    ({"periods": [{"period": "PARCIAL 1", "remove": ["closes"]}], "activities": [{"activity": "12", "extend_days": 1}]},
     (datetime(2026, 8, 10), None), (datetime(2026, 9, 12, 8, 0), datetime(2026, 9, 14, 23, 59))),
    # "The homework of Parcial 1", said as the period and as its one activity: only that activity.
    ({"periods": [{"period": "PARCIAL 1", "remove": ["closes"]}], "activities": [{"activity": "11", "remove": ["closes"]}]},
     (datetime(2026, 8, 10), None), None),
])
def test_a_date_can_be_taken_away(my_course, sign_in, edits, essay, exam):
    _, _, course, terms, keys, plan, dated = _plan(my_course, sign_in, _readings())
    draft = course_dates.plan_date_change(plan, edits, terms, dated)
    assert draft.windows == plan.windows  # the period keeps its own dates
    assert {cmid: (own.opens, own.closes) for cmid, own in draft.activities.items()} == {
        cmid: own for cmid, own in (("11", essay), ("12", exam)) if own}
    writes = _writes(course, keys, draft)
    assert writes["11"] == {"allowsubmissionsfromdate": essay[0], "duedate": essay[1]}
    assert writes.get("12") == (exam and {"timeopen": exam[0], "timeclose": exam[1]})


@pytest.mark.parametrize("edits", [
    {"activities": [{"activity": "11", "remove": ["closes"], "closes": "2026-09-20"}]},
    {"activities": [{"activity": "11", "remove": ["closes"], "extend_days": 2}]},
    {"activities": [{"activity": "11", "remove": ["late"]}]}, {"activities": [{"activity": "11", "remove": "closes"}]},
    {"periods": [{"period": "PARCIAL 1", "remove": ["ends"]}]}, {"activities": ["11"]}, {"activities": {"activity": "11"}}])
def test_a_date_that_goes_and_stays_at_once_is_refused(my_course, sign_in, edits):
    _, _, _, terms, _, plan, dated = _plan(my_course, sign_in, _readings())
    with pytest.raises(editor.DateError, match="could not be read"):
        course_dates.plan_date_change(plan, edits, terms, dated)


def test_the_planner_can_only_remove_dates_that_activities_have():
    offered = course_dates.schema(["PARCIAL 1"], ["11"])["properties"]
    for one in ("periods", "activities"):
        assert offered[one]["items"]["properties"]["remove"]["items"]["enum"] == ["opens", "closes"]
    assert "remove" not in course_dates.schema(["PARCIAL 1"])["properties"]["periods"]["items"]["properties"]


def _refresh(monkeypatch):
    def refresh(professor, course, *, on_step):
        with Session(engine, expire_on_commit=False) as sess:
            moodle_dates.save(sess, course, _readings())

    monkeypatch.setattr(moodle_dates, "refresh", refresh)


def test_the_chat_takes_a_due_date_away_and_can_confirm_it(my_course, sign_in, monkeypatch):
    _refresh(monkeypatch)
    client, professor, course, job, csrf, launched = _dated_chat(
        my_course, sign_in, monkeypatch, {"activities": [{"activity": "11", "remove": ["closes"]}]}, saved_plan=False)
    result = job["result"]
    text, dates = result["answer"]["text"], result["dates"]
    assert "**Short essay**: closes Sun 13 Sep 2026, 23:55 → no date" in text or "**Short essay**: closes Sun 13 Sep 2026, 23:59 → no date" in text
    assert "Without a due date, an assignment never closes" in text and dates["writable"] == 1 and dates["approval"]
    [change], notes = dates["comparison"]["changes"], dates["comparison"]["notes"]
    assert change["field"] == "closes" and change["after"] == {"at": None, "label": "no date"}
    assert notes[0]["code"] == "no_close"
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply", data={"csrf": csrf},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        own = editor.load(sess, course, terms).activities["11"]
    assert own.closes is None and own.opens == datetime(2026, 8, 10)


def test_an_exam_without_a_close_says_so_in_its_own_words_and_in_spanish(my_course, sign_in, monkeypatch):
    _refresh(monkeypatch)
    _, _, _, job, _, _ = _dated_chat(
        my_course, sign_in, monkeypatch, {"periods": [{"period": "PARCIAL 1", "remove": ["closes"]}]}, saved_plan=False)
    text = job["result"]["answer"]["text"]
    assert text.count("→ no date") == 2 and "an assignment never closes" in text  # the essay is one of them
    assert course_dates.card_notes(1, "es", no_close="other")[0] == ("no_close", "Sin fecha de cierre, una actividad nunca cierra.")
    assert "cut-off" not in course_dates.card_notes(1, "en", no_close="other")[0][1]


def test_what_grades_itself_at_the_close_asks_before_losing_it(my_course, sign_in):
    _, _, _, terms, _, plan, dated = _plan(my_course, sign_in, _readings())
    graded = plan.model_copy(update={"scheduled_grading": True, "grading_periods": [], "graded_activities": {
        "11": editor.ActivityGrading(period="PARCIAL 1")}})
    assert editor.never_graded(graded, dated) == []
    gone = course_dates.plan_date_change(graded, {"activities": [{"activity": "11", "remove": ["closes"]}]}, terms, dated)
    assert editor.never_graded(gone, dated) == ["11"]


def test_the_stored_dates_follow_a_cutoff_that_went_with_its_due_date(my_course, sign_in):
    readings = _readings()
    readings["11"]["fields"]["cutoffdate"] = {**readings["11"]["fields"]["duedate"], "day": 15}
    _, _, course, terms, keys, plan, dated = _plan(my_course, sign_in, readings)
    draft = course_dates.plan_date_change(plan, {"activities": [{"activity": "11", "remove": ["closes"]}]}, terms, dated)
    with Session(engine) as sess:
        preview, _, _ = editor.preview(sess, course, draft, keys)
        [essay] = preview.writable
        assert essay.close_field == "duedate" and essay.close_at is None and essay.dependents == ("cutoffdate",)
        moodle_dates.record_written(sess, course, preview, {"11"}, {"11": {"duedate": None, "cutoffdate": None}})
        fields = moodle_dates.stored(sess, course)["activities"]["11"]["fields"]
    assert [fields[name]["enabled"] for name in ("allowsubmissionsfromdate", "duedate", "cutoffdate")] == [True, False, False]


def _fields(html):
    form = _Form()
    form.feed(html)
    return form.fields


def test_the_dates_page_says_where_its_plan_started_and_keeps_own_dates_through_the_form(my_course, sign_in):
    client, professor, course, *_ = _plan(my_course, sign_in)
    page = client.get(f"/courses/{course.id}/cronograma").text
    assert 'data-dates-source="moodle"' in page and 'data-dates-own="1"' in page and "data-dates-draft" not in page
    assert "data-moodle-read" in page and 'data-fresh="yes"' in page and "data-dates-read-start" in page
    fields = _fields(page)
    assert fields["plan_base"] and fields["csrf"]
    again = client.post(f"/courses/{course.id}/cronograma/editor", data={**fields, "action": "preview"}).text
    assert 'data-dates-own="1"' in again and "data-dates-draft" not in again
    # A copy that was tampered with is ignored: the starting plan is used instead.
    body, signature = fields["plan_base"].rsplit(".", 1)
    assert routes_dates._posted_plan(course, body + "." + "0" * len(signature)) is None
    # Moving the period on the page moves the essay with it, and the page calls it unsaved.
    moved = {**fields, "period_PARCIAL 1_opens": "2026-08-11T00:00", "period_PARCIAL 1_closes": "2026-09-14T23:59",
             "period_PARCIAL 1_exam_opens": "2026-09-13T08:00", "period_PARCIAL 1_exam_closes": "2026-09-14T23:59"}
    draft = client.post(f"/courses/{course.id}/cronograma/editor", data={**moved, "action": "preview"}).text
    assert "data-dates-draft" in draft and "Short essay" in draft
    shown = routes_dates._posted_plan(course, _fields(draft)["plan_base"])
    assert shown.activities["11"].closes == OUTLIER + timedelta(days=1)


def test_the_dates_page_reads_moodle_on_demand(my_course, sign_in, monkeypatch):
    client, professor, course, *_ = _plan(my_course, sign_in)
    work = []
    monkeypatch.setattr(routes_dates.jobs, "launch", lambda job_id, kind, **kwargs: work.append((job_id, kwargs)))
    url = f"/courses/{course.id}/cronograma/read"
    assert client.post(url, data={"csrf": "nope"}).status_code == 403
    started = client.post(url, data={"csrf": routes_dates._date_csrf(professor.id, course.id)})
    assert started.status_code == 303 and len(work) == 1
    job_id, kwargs = work[0]
    assert started.headers["location"] == f"/courses/{course.id}/cronograma?read_job={job_id}"
    assert kwargs["params"] == {"target": course.id, "action": "read"}

    monkeypatch.setattr(moodle_dates, "refresh", lambda professor, course, *, on_step: on_step(moodle_dates.READING))
    result = kwargs["work"](job_id)
    assert result["ok"] and result["read_at"]
    running = client.get(f"/courses/{course.id}/cronograma/reads/{job_id}").text
    assert 'data-dates-read' in running and "every 2s" in running
    jobs.update(job_id, status="done", result=result)
    fragment = client.get(f"/courses/{course.id}/cronograma/reads/{job_id}").text
    assert 'data-status="done"' in fragment and "every 2s" not in fragment and "Reload Dates" in fragment
    # A schedule job's progress page does not open a reading, nor the other way round.
    assert client.get(f"/courses/{course.id}/cronograma/jobs/{job_id}").status_code == 404


def test_a_dates_job_that_fails_early_puts_the_plan_and_scheduled_runs_back(my_course, sign_in, monkeypatch):
    from musai.automation import credentials
    from musai.coursedates.plan import ActivityPlan, CoursePlan, FieldChange
    from musai.models import Partial
    from musai.moodle_spaces import course_host
    from sqlmodel import select

    _, professor, course, *_ = _plan(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        partial = sess.exec(select(Partial).where(Partial.course_id == course.id)).first()
        run = ScheduledGradingRun(course_id=course.id, partial_id=partial.id, professor_id=professor.id,
                                  phase="on_time", due_at=datetime.utcnow() + timedelta(days=3),
                                  original_deadline=datetime.utcnow() + timedelta(days=3), scope={}, state="cancelled")
        sess.add(run)
        store.save_settings(sess, course.id, date_editor={"new": "plan"})
        sess.commit()
        run_id = run.id
    plan = CoursePlan(idc="117", activities=[ActivityPlan(
        cmid="11", modname="assign", name="Short essay", section=8, tab_label="", status=PLANNED,
        changes=[FieldChange("duedate", True, datetime(2026, 9, 20, 23, 55))])])

    def missing(*args, **kwargs):
        raise credentials.CredentialsMissing("no login")

    monkeypatch.setattr(credentials, "resolve_for_professor", missing)
    result = routes_dates._apply_editor(1, professor.id, course.id, ("117", course_host(course)), plan, {},
                                        previous_plan=None, cancelled={run_id: False})
    assert not result["ok"] and "Moodle login" in result["error"]
    with Session(engine) as sess:
        assert store.load(sess, course)["date_editor"] is None
        assert sess.get(ScheduledGradingRun, run_id).state == "scheduled"

    # An exception inside the job does the same.
    monkeypatch.setattr(credentials, "resolve_for_professor", lambda *args, **kwargs: object())
    from musai.coursedates import apply

    def broken(**kwargs):
        raise RuntimeError("browser crashed")

    monkeypatch.setattr(apply, "apply_plan", broken)
    with Session(engine) as sess:
        store.save_settings(sess, course.id, date_editor={"new": "plan"})
        sess.get(ScheduledGradingRun, run_id).state = "cancelled"
        sess.commit()
    with pytest.raises(RuntimeError):
        routes_dates._apply_editor(1, professor.id, course.id, ("117", course_host(course)), plan, {},
                                   previous_plan=None, cancelled={run_id: False})
    with Session(engine) as sess:
        assert store.load(sess, course)["date_editor"] is None
        assert sess.get(ScheduledGradingRun, run_id).state == "scheduled"


def test_openings_left_off_in_moodle_still_give_a_plan_that_writes_nothing(my_course, sign_in):
    """Codex, December 19: both openings off and both deadlines on left no complete window, so the
    plan fell back to the suggestion and would have turned the openings on."""
    readings = _readings()
    for cmid, field in (("11", "allowsubmissionsfromdate"), ("12", "timeopen")):
        readings[cmid]["fields"][field] = {**readings[cmid]["fields"][field], "enabled": False}
    _, _, course, terms, keys, plan, _ = _plan(my_course, sign_in, readings)
    with Session(engine) as sess:
        assert editor.load_with_source(sess, course, terms)[1] == "moodle"
    assert plan.windows["PARCIAL 1"].closes == datetime(2026, 9, 13, 23, 59)
    assert plan.activities["11"].opens is None and plan.activities["12"].opens is None
    assert _writes(course, keys, plan) == {}
    moved = course_dates.plan_date_change(plan, {"periods": [{"period": "PARCIAL 1", "extend_days": 1}]}, terms)
    writes = _writes(course, keys, moved)
    assert writes["12"] == {"timeopen": None, "timeclose": datetime(2026, 9, 14, 23, 59)}


def test_the_receipt_keeps_the_writers_read_back_count(my_course, sign_in, monkeypatch):
    from musai.automation import credentials
    from musai.coursedates import apply
    from musai.coursedates.plan import ActivityPlan, CoursePlan, FieldChange
    from musai.moodle_spaces import course_host

    _, professor, course, *_ = _plan(my_course, sign_in)
    plan = CoursePlan(idc="117", activities=[ActivityPlan(
        cmid="11", modname="assign", name="Short essay", section=8, tab_label="", status=PLANNED,
        changes=[FieldChange("duedate", True, datetime(2026, 9, 20, 23, 55))])])
    monkeypatch.setattr(credentials, "resolve_for_professor", lambda *args, **kwargs: object())
    monkeypatch.setattr(routes_dates.jobs, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(apply, "apply_plan", lambda **kwargs: {"ok": True, "failures": [], "verified": 3})
    with Session(engine) as sess:
        store.save_settings(sess, course.id, date_editor={"new": "plan"})
    result = routes_dates._apply_editor(1, professor.id, course.id, ("117", course_host(course)), plan, {},
                                        previous_plan=None)
    assert result["verified"] == 3 and "_saved" not in result
    with Session(engine) as sess:
        assert store.load(sess, course)["date_editor"] == {"new": "plan"}  # a write was verified: the plan stays
