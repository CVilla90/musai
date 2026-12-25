"""Last term's dates moved to a new term: every professor's first job in January.

Found December 23, 2026: a course with weekly homework could not be moved to January at all. The chat refused
"classes start January 18 and end May 28", and the Dates page said an activity would close before it opens.
"""

import json
from datetime import date, datetime, timedelta

import pytest
from sqlmodel import Session

from musai.ai import gemini
from musai.assistant import course_dates, course_reader
from musai.coursedates import current as moodle_dates
from musai.coursedates import editor
from musai.db import engine
import musai.web.app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_dates
from tests.test_course_dates_chat import _dated_chat, course_already_read  # noqa: F401  (fixture)
from tests.test_dates_from_moodle import _course_with_readings, _raw, _readings

REAL_ROUTE = course_reader.route  # conftest replaces it in every test

REGULAR = ("PARCIAL 1", "PARCIAL 2", "EXAMEN FINAL ORDINARIO")
TERMS = [{"key": key, "label": key.title(), "special": False} for key in REGULAR] + [
    {"key": "EXTRAORDINARIO", "label": "Make-up Exam", "special": True}]
WHOLE = {"course_starts": "2027-01-18", "course_ends": "2027-05-28", "periods": []}
EACH = {"periods": [{"period": "PARCIAL 1", "opens": "2027-01-18", "closes": "2027-02-28"},
                    {"period": "PARCIAL 2", "opens": "2027-03-01", "closes": "2027-04-18"},
                    {"period": "EXAMEN FINAL ORDINARIO", "opens": "2027-04-19", "closes": "2027-05-28"}]}


def _fall():
    """Three periods of five weeks, one homework a week from Monday to Sunday, and an exam on each last weekend."""
    windows, activities = {}, {}
    for index, key in enumerate(REGULAR):
        opens = datetime(2026, 8, 10) + timedelta(weeks=5 * index)
        closes = opens + timedelta(days=34, hours=23, minutes=59)
        windows[key] = editor.Window(opens=opens, closes=closes, exam_opens=closes - timedelta(hours=39, minutes=59),
                                     exam_closes=closes)
        for week in range(5):
            start = opens + timedelta(weeks=week)
            activities[f"{index}.{week}"] = editor.ActivityDates(
                period=key, opens=start, closes=start + timedelta(days=6, hours=23, minutes=55))
    windows["EXTRAORDINARIO"] = editor.Window(opens=datetime(2026, 11, 30), closes=datetime(2026, 12, 6, 23, 59))
    return editor.Schedule(starts=date(2026, 8, 10), ends=date(2026, 11, 22), windows=windows, activities=activities)


def _place(plan, cmid):
    """(which week of its period, weekday it opens, days open)."""
    own = plan.activities[cmid]
    return ((own.opens - plan.windows[own.period].opens).days // 7, own.opens.weekday(), (own.closes - own.opens).days)


@pytest.mark.parametrize("edits, ends", [
    (WHOLE, date(2027, 5, 28)), (EACH, date(2027, 5, 28)),
    ({"course_starts": "2027-01-18", "periods": []}, date(2027, 5, 2)),  # the course keeps its length
    ({"course_starts": "2027-01-18", "course_move_days": 161, "periods": []}, date(2027, 5, 2)),  # said twice
    ({"course_move_days": 161, "periods": []}, date(2027, 5, 2)),
])
def test_every_way_to_ask_moves_the_course_with_its_activities(edits, ends):
    old = _fall()
    new = course_dates.plan_date_change(old, edits, TERMS)
    assert (new.starts, new.ends) == (date(2027, 1, 18), ends)
    assert new.windows["PARCIAL 1"].opens == datetime(2027, 1, 18)
    assert new.windows["EXAMEN FINAL ORDINARIO"].closes == datetime.combine(ends, datetime.max.time()).replace(
        second=0, microsecond=0)
    assert all(_place(new, cmid) == _place(old, cmid) for cmid in old.activities)  # same week, same weekday
    for key in REGULAR:  # a weekend exam is still the period's last weekend
        assert new.windows[key].exam_closes == new.windows[key].closes
        assert new.windows[key].exam_closes - new.windows[key].exam_opens == timedelta(hours=39, minutes=59)
    assert new.windows["EXTRAORDINARIO"].opens.date() == ends + timedelta(days=8)


@pytest.mark.parametrize("edits", [WHOLE, {"course_starts": "2027-01-18", "periods": []}])  # another length, the same one
def test_the_time_to_grade_one_activity_moves_to_the_new_term(edits):
    old = _fall()
    own, period = editor.ActivityGrading(period="PARCIAL 1", at=datetime(2026, 8, 25, 9)), editor.ActivityGrading(
        period="PARCIAL 2", at=datetime(2026, 10, 20, 8))
    old = editor.Schedule.model_validate(old.model_dump() | {"scheduled_grading": True, "grading_periods": [],
                                                             "graded_activities": {"0.1": own.model_dump(), "77": period.model_dump()}})
    new = course_dates.plan_date_change(old, edits, TERMS)
    late = new.graded_activities["0.1"].at - new.activities["0.1"].closes
    assert late == own.at - old.activities["0.1"].closes  # homework of its own: as long after its close
    assert new.graded_activities["77"].at - new.windows["PARCIAL 2"].closes == period.at - old.windows["PARCIAL 2"].closes
    assert not editor.overtaken(new, {"0.1": {"period": "PARCIAL 1", "exam": False}, "77": {"period": "PARCIAL 2", "exam": False}})
    week = course_dates.plan_date_change(old, {"course_move_days": 7, "periods": []}, TERMS)
    assert week.graded_activities["0.1"].at == own.at  # the same term: the professor is asked, as before


def test_whole_weeks_stay_whole_weeks():
    new = course_dates.plan_date_change(_fall(), WHOLE, TERMS)
    assert [(w.opens.date(), w.closes.date()) for w in (new.windows[key] for key in REGULAR)] == [
        (date(2027, 1, 18), date(2027, 2, 28)), (date(2027, 3, 1), date(2027, 4, 11)), (date(2027, 4, 12), date(2027, 5, 28))]


def test_a_shorter_term_keeps_every_activity_inside_its_period():
    new = course_dates.plan_date_change(_fall(), {**WHOLE, "course_ends": "2027-03-21"}, TERMS)
    for own in new.activities.values():
        window = new.windows[own.period]
        assert window.opens <= own.opens < own.closes <= window.closes


def test_the_dates_page_suggestion_carries_the_activities_to_the_new_term():
    old = _fall()
    new = editor.carry(old, editor.suggested(date(2027, 1, 18), date(2027, 5, 28), "semester", 0, old.late, TERMS))
    assert all(_place(new, cmid) == _place(old, cmid) for cmid in old.activities)


def test_an_exam_without_an_exam_window_stays_at_the_end_of_its_period():
    old = _fall()
    quiz = editor.ActivityDates(period="PARCIAL 1", exam=True, opens=datetime(2026, 9, 12, 9), closes=datetime(2026, 9, 12, 11))
    old = old.model_copy(update={"activities": {"9": quiz}, "windows": {
        key: window.model_copy(update={"exam_opens": None, "exam_closes": None}) for key, window in old.windows.items()}})
    new = editor.carry(old, editor.suggested(date(2027, 1, 18), date(2027, 5, 28), "semester", 0, old.late, TERMS))
    assert new.windows["PARCIAL 1"].closes.date() == date(2027, 2, 28)
    assert (new.activities["9"].opens, new.activities["9"].closes) == (datetime(2027, 2, 27, 9), datetime(2027, 2, 27, 11))


def test_a_calendar_still_open_in_january_is_last_terms_too():
    old = _fall()
    late = old.windows["EXAMEN FINAL ORDINARIO"].model_copy(update={"closes": datetime(2027, 1, 31, 23, 59)})
    old = editor.Schedule.model_validate(old.model_dump() | {"ends": date(2027, 1, 31), "windows": {
        **{key: window.model_dump() for key, window in old.windows.items()}, "EXAMEN FINAL ORDINARIO": late.model_dump(),
        "EXTRAORDINARIO": {"opens": datetime(2027, 2, 8), "closes": datetime(2027, 2, 14)}}})
    new = course_dates.plan_date_change(old, WHOLE, TERMS)
    assert min(own.opens for own in new.activities.values()) == datetime(2027, 1, 18) and new.ends == date(2027, 5, 28)


@pytest.mark.parametrize("edits, words", [
    ({"periods": [EACH["periods"][0]]}, course_dates.LAST_TERM),  # the rest would stay in last term
    ({"periods": [{"period": "EXAMEN FINAL ORDINARIO", "opens": "2026-11-26", "closes": "2026-11-29"}]},
     "Regular grading periods must fit inside the course dates."),  # a few days over is not a new term
    ({"course_starts": "2026-09-21", "periods": []}, course_dates.ENDS_BEFORE),
    ({"course_move_days": 400, "periods": []}, "Move the course by at most one year at a time."),
])
def test_what_cannot_be_planned_says_what_to_say(edits, words):
    with pytest.raises(ValueError) as refused:
        course_dates.plan_date_change(_fall(), edits, TERMS)
    assert editor.error_message(refused.value) == words


def test_a_first_day_a_little_later_trims_the_first_period():
    old = _fall().model_copy(update={"activities": {}})
    new = course_dates.plan_date_change(old, {"course_starts": "2026-08-17", "periods": []}, TERMS)
    assert (new.starts, new.windows["PARCIAL 1"].opens) == (date(2026, 8, 17), datetime(2026, 8, 17))
    assert new.windows["PARCIAL 1"].closes == old.windows["PARCIAL 1"].closes


def test_every_activity_in_one_window_of_the_new_term():
    new = course_dates.plan_date_change(_fall(), {"periods": [], "course_window": {"opens": "2027-01-18", "closes": "2027-05-28"}}, TERMS)
    assert (new.starts, new.ends, new.activities) == (date(2027, 1, 18), date(2027, 5, 28), {})


# ── what Moodle holds ─────────────────────────────────────────────────────────

def test_weekly_homework_makes_a_period_of_all_its_weeks():
    """The first week used to be the whole period, so "grade Parcial 1 when it closes" meant after one week."""
    weeks = [(datetime(2026, 8, 10) + timedelta(weeks=n), datetime(2026, 8, 16, 23, 55) + timedelta(weeks=n)) for n in range(5)]
    assert moodle_dates._window_pair(weeks, (None, None)) == (weeks[0][0], weeks[-1][1])
    # Two homeworks are weekly too (found in a live try, December 23, 2026: only the first counted).
    assert moodle_dates._window_pair(weeks[:2], (None, None)) == (weeks[0][0], weeks[1][1])
    shared = [weeks[0]] * 3 + [weeks[1]]
    assert moodle_dates._window_pair(shared, (None, None)) == weeks[0]  # most of them share one: that is the period


def test_a_period_nobody_dated_goes_back_to_the_term_of_the_others(my_course, sign_in):
    _, _, course = _course_with_readings(my_course, sign_in)
    with Session(engine) as sess:
        terms, _ = editor.definitions(sess, course)
        spring = editor.suggested(date(2027, 1, 18), date(2027, 5, 2), "semester", 0, editor.LatePolicy(), terms)
        plan = moodle_dates.schedule(sess, course, terms, moodle_dates.stored(sess, course), spring)
    assert plan.windows["PARCIAL 1"].opens == datetime(2026, 8, 10)
    assert all(plan.windows[key].closes.year == 2026 for key in REGULAR)
    moved = course_dates.plan_date_change(plan, WHOLE, terms)
    assert (moved.starts, moved.ends) == (date(2027, 1, 18), date(2027, 5, 28))


def test_one_request_in_the_chat_dates_the_new_term(my_course, sign_in, monkeypatch):
    def read(professor, course, on_step=None):
        with Session(engine) as sess:
            readings = _readings(essay_due=datetime(2026, 8, 30, 23, 55))
            essay = readings["11"]["fields"]
            essay["allowsubmissionsfromdate"] = _raw(datetime(2026, 8, 17), minutes=list(range(0, 60, 5)))
            moodle_dates.save(sess, course, readings)
        return ""
    monkeypatch.setattr(moodle_dates, "refresh", read)
    client, _, course, job, csrf, launched = _dated_chat(my_course, sign_in, monkeypatch, WHOLE, saved_plan=False)
    text = job["result"]["answer"]["text"]
    assert "2027" in text and job["result"]["answer"]["applicable"], text  # confirmed from the card, no other page
    done = client.post(f"/courses/{course.id}/content-assistant/{job['id']}/dates/apply", data={"csrf": csrf},
                       headers={"HX-Request": "true"})
    assert done.status_code == 200 and len(launched) == 1
    with Session(engine) as sess:
        terms, keys = editor.definitions(sess, course)
        plan, source = editor.load_with_source(sess, course, terms)
        writes = {item.cmid: {change.field: change.when for change in item.changes}
                  for item in editor.preview(sess, course, plan, keys)[0].writable}
    assert source == "saved" and (plan.starts, plan.ends) == (date(2027, 1, 18), date(2027, 5, 28))
    assert writes and all(when is None or when.year == 2027 for fields in writes.values() for when in fields.values())


def test_the_dates_page_forgives_last_terms_last_day(my_course, sign_in, monkeypatch):
    client, professor, course = _course_with_readings(my_course, sign_in)
    page = client.post(f"/courses/{course.id}/cronograma/editor", data={
        "csrf": routes_dates._date_csrf(professor.id, course.id), "action": "calculate", "term": "semester",
        "starts": "2027-01-18", "ends": "2026-11-22", "exam_duration": "0", "exam_unit": "day"})
    assert 'name="starts" value="2027-01-18"' in page.text and 'name="ends" value="2027-05-16"' in page.text  # 15 weeks and the break
    assert "Spring break: Monday, March 22" in page.text and "data-spring-break" in page.text


# ── what Gemini answers ───────────────────────────────────────────────────────

@pytest.mark.parametrize("prompt", [
    "Las clases empiezan el 18 de enero y terminan el 28 de mayo", "classes start January 18 and end May 28th",
    "18/01 al 28/05", "del 18 ene al 28 may", "2027-01-18 to 2027-05-28"])
def test_a_misread_date_is_noticed(prompt):
    assert not course_dates.misread(WHOLE, prompt)
    assert course_dates.misread({**WHOLE, "course_ends": "2027-02-28"}, prompt)


def test_dates_not_named_as_such_are_left_alone():
    assert not course_dates.misread({"periods": [{"period": "PARCIAL 1", "extend_days": 7}]}, "a week after May 28")
    assert not course_dates.misread({"course_starts": "2027-05-18", "course_ends": "2027-05-28"}, "del 18 al 28 de mayo")
    assert not course_dates.misread({"course_ends": "2027-05-27"}, "end it on May 27, because May 28 is a holiday")


def test_period_days_left_out_are_noticed():
    text = "P1: 18 ene - 28 feb; P2: 1 mar - 18 abr; ordinario: 19 abr - 28 may"
    assert not course_dates.misread(EACH, text)
    assert course_dates.misread(WHOLE, text)
    assert not course_dates.misread({"periods": [], "unclear": "Which year?"}, text)  # it already asks


def test_a_year_already_gone_is_put_right():
    starts, today = date(2026, 8, 10), date(2026, 12, 23)
    fix = lambda edits, prompt: course_dates.this_coming(edits, prompt, starts, today)
    gone = {"periods": [{"period": "PARCIAL 1", "opens": "2026-01-18 08:00", "closes": "2026-02-28"}], "course_move_days": 0}
    assert fix(gone, "del 18 de enero al 28 de febrero")["periods"] == [
        {"period": "PARCIAL 1", "opens": "2027-01-18 08:00", "closes": "2027-02-28"}]
    assert fix(gone, "del 18 de enero al 28 de febrero de 2026") is gone  # they wrote the year
    this_term = {"periods": [{"period": "PARCIAL 1", "closes": "2026-09-13"}]}
    assert fix(this_term, "cerró el 13 de septiembre") is this_term
    assert fix({"course_starts": "soon"}, "soon") == {"course_starts": "soon"}


@pytest.mark.parametrize("answers, ends", [
    (["2027-02-28", "2027-05-28"], "2027-05-28"),   # read well the second time
    (["2027-02-28", "2027-02-28"], "2027-02-28"),   # the same twice: it is what it means, and the card shows it
    (["2027-02-28", "2027-03-28"], None),           # two different misreadings: ask
])
def test_a_misread_date_is_asked_again_once(monkeypatch, answers, ends):
    import json

    asked = []

    def generate(**kwargs):
        asked.append(1)
        return gemini.AiResult(ok=True, text=json.dumps({**WHOLE, "course_ends": answers[len(asked) - 1]}), tokens_in=10, calls=1)
    monkeypatch.setattr(gemini, "generate", generate)
    edits, result = course_dates.interpret(prompt="del 18 de enero al 28 de mayo", current=_fall(), definitions=TERMS,
                                           conversation=[], lang="es")
    assert edits.get("course_ends") == ends and (ends or "otra vez" in edits["unclear"])
    assert len(asked) == result.calls == 2 and result.tokens_in == 20  # both are booked


def test_a_doubtful_date_is_not_proposed_when_the_second_reading_fails(monkeypatch):
    import json

    answers = [gemini.AiResult(ok=True, text=json.dumps({**WHOLE, "course_ends": "2027-02-28"}), tokens_in=10, calls=1),
               gemini.AiResult(ok=False, reason="budget")]
    monkeypatch.setattr(gemini, "generate", lambda **kwargs: answers.pop(0))
    edits, result = course_dates.interpret(prompt="del 18 de enero al 28 de mayo", current=_fall(), definitions=TERMS,
                                           conversation=[], lang="es")
    assert edits is None and (result.reason, result.tokens_in, result.calls) == ("budget", 10, 1)


def test_one_students_extra_days_never_move_the_whole_group(monkeypatch):
    """Found December 23, 2026: "give Ana two more days on homework 3" extended it for everyone."""
    from musai.ai import gemini
    from musai.ai.gemini import AiResult

    def answered(edits, lang="en"):
        monkeypatch.setattr(gemini, "generate", lambda **asked: AiResult(ok=True, text=json.dumps(edits)))
        now = editor.Schedule(starts=date(2026, 8, 10), ends=date(2026, 11, 22), windows={})
        return course_dates.interpret(prompt="Give Ana two more days on homework 3", current=now, definitions=[], conversation=[],
                                      lang=lang)[0]

    change = {"periods": [], "activities": [{"activity": "7", "extend_days": 2}]}
    assert answered({**change, "only_students": "Ana"}) == {"some_students": True}  # `course_student_dates` takes it from here
    assert answered(change) == change


@pytest.mark.parametrize("words, prompt, only_some", [
    ("Ana", "Give Ana two more days on homework 3", True), ("los que faltaron", "Dale a los que faltaron hasta el viernes", True),
    ("Juan Perez y Ana", "Juan Pérez y Ana tienen hasta el lunes", True), ("alumnos que no entregaron", "dales más días a los alumnos que no entregaron", True),
    ("la tarea 3", "dale 3 días más a la tarea 3", False), ("everyone", "give everyone two more days", False),
    ("dales", "Dales dos días más en la tarea 5", False), ("students", "students can submit until Friday", False),
    ("todos los alumnos", "una semana para todos los alumnos", False), ("Pedro", "dale 3 días más a la tarea 3", False), (None, "x", False),
])
def test_only_students_the_professor_named_are_singled_out(words, prompt, only_some):
    assert course_dates.singled_out(words, prompt) is only_some


@pytest.mark.parametrize("prompt, kind", [
    ("dale 3 días más a la tarea 3", "dates"), ("give the essay two more days", "dates"), ("Dale más tiempo al quiz 2", "dates"),
    ("dale 3 días más a Pedro en la tarea 3", "question"), ("give Ana two more days on the essay", "question"),
    ("dale otro título a la tarea 3", "question"),
])
def test_days_given_to_an_activity_are_for_the_group(monkeypatch, prompt, kind):
    from musai.ai import gemini
    from musai.ai.gemini import AiResult

    monkeypatch.setattr(gemini, "generate", lambda **asked: AiResult(ok=True, text='{"kind": "question"}'))
    assert REAL_ROUTE(prompt)[0] == kind
