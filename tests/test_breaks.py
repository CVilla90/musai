"""Spring break: nothing closes in it, and it is not class time (the owner, December 25, 2026)."""
from datetime import date

import pytest

from musai.coursedates import breaks, editor, periods, store
from musai.models import Semester

TERMS = [{"key": key, "label": key, "special": False} for key in editor.PERIODS[:3]]


def suggested(starts, ends=None, exam_days=0):
    return editor.suggested(starts, ends, "semester", exam_days * 1440, editor.LatePolicy(), TERMS)


@pytest.mark.parametrize(("year", "sunday"), [(2024, (3, 31)), (2025, (4, 20)), (2026, (4, 5)), (2027, (3, 28)), (2028, (4, 16)), (2038, (4, 25))])
def test_easter(year, sunday):
    assert breaks.easter(year) == date(year, *sunday) and breaks.easter(year).weekday() == 6


def test_the_break_is_holy_week_and_easter_week_as_in_the_universitys_2026_calendar():
    assert breaks.spring(2026) == (date(2026, 3, 30), date(2026, 4, 12)) and breaks.spring(2027) == (date(2027, 3, 22), date(2027, 4, 4))


def test_fifteen_weeks_of_classes_end_on_the_owners_last_day():
    plan = suggested(date(2027, 1, 25), exam_days=7)
    first, second, third = (plan.windows[key] for key in editor.PERIODS[:3])
    assert plan.ends == date(2027, 5, 23)
    assert [(w.opens.date(), w.closes.date()) for w in (first, second, third)] == [
        (date(2027, 1, 25), date(2027, 2, 28)), (date(2027, 3, 1), date(2027, 4, 18)), (date(2027, 4, 19), date(2027, 5, 23))]
    assert [w.exam_opens.date() for w in (first, second, third)] == [date(2027, 2, 22), date(2027, 4, 12), date(2027, 5, 17)]


@pytest.mark.parametrize("starts", [date(2027, 1, 11), date(2027, 1, 18), date(2027, 2, 1), date(2027, 2, 15), date(2028, 1, 24)])
@pytest.mark.parametrize("exam_days", [0, 3, 7, 10])
def test_nothing_closes_and_no_exam_opens_in_the_break(starts, exam_days):
    plan = suggested(starts, exam_days=exam_days); first, last = breaks.spring(starts.year)
    windows = [plan.windows[key] for key in editor.PERIODS[:3]]
    assert windows[-1].closes.date() == plan.ends and all(b.opens.date() == a.closes.date() + breaks.timedelta(days=1) for a, b in zip(windows, windows[1:]))
    for window in windows:
        assert not first <= window.closes.date() <= last and not (window.exam_opens and first <= window.exam_opens.date() <= last)


def test_a_course_without_the_break_inside_is_the_same_as_before():
    plan = suggested(date(2026, 8, 10))
    assert plan.ends == date(2026, 11, 22) and [plan.windows[key].closes.date() for key in editor.PERIODS[:3]] == [
        date(2026, 9, 13), date(2026, 10, 18), date(2026, 11, 22)]
    assert breaks.inside(date(2027, 3, 24), date(2027, 6, 1)) is None and breaks.inside(date(2027, 1, 25), date(2027, 3, 26)) is None


def test_the_two_calendars_agree():
    calendar = periods.split_periods(date(2027, 1, 25), date(2027, 5, 23))
    assert [(p.ends_on, p.exam_opens_on) for p in calendar.periods] == [
        (date(2027, 2, 28), date(2027, 2, 22)), (date(2027, 4, 18), date(2027, 4, 12)), (date(2027, 5, 23), date(2027, 5, 17))]
    assert calendar.leftover_days == 0 and any("primavera" in note for note in calendar.notes)


def test_the_suggested_spring_course_is_the_universitys():
    assert store.suggest_window(Semester(name="2027-1", starts_on=date(2027, 1, 1), ends_on=date(2027, 6, 30))) == ("2027-01-25", "2027-05-23")
