"""The university's spring break: Holy Week and Easter week. Nobody teaches, so nothing should be due.

UACH's 2026 calendar has it from March 30 to April 13, with Easter on April 5. The days follow Easter, so they are
computed for every year. They only shape the calendar MUS+AI suggests: dates a professor sets are never changed.
"""

from datetime import date, timedelta


def easter(year: int) -> date:
    """Easter Sunday in the Gregorian calendar (the anonymous algorithm)."""
    a, (b, c) = year % 19, divmod(year, 100)
    (d, e), g = divmod(b, 4), (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    n = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * n) // 451
    month, day = divmod(h + n - 7 * m + 114, 31)
    return date(year, month, day + 1)


def spring(year: int) -> tuple[date, date]:
    """The Monday before Easter and the Sunday after it, both included."""
    sunday = easter(year)
    return sunday - timedelta(days=6), sunday + timedelta(days=7)


def inside(starts: date, ends: date) -> tuple[date, date] | None:
    """The spring break a course has between its first and last day, whole. A course that starts or ends in it has none."""
    first, last = spring(ends.year)
    return (first, last) if starts < first and last < ends else None


def days(gap: tuple[date, date] | None) -> int:
    return (gap[1] - gap[0]).days + 1 if gap else 0


def last_day(starts: date, size: int, gap: tuple[date, date] | None) -> date:
    """The day that completes `size` days of classes from `starts`, without counting the break."""
    end = starts + timedelta(days=size - 1)
    return end + timedelta(days=days(gap)) if gap and starts <= gap[0] <= end else end


def lengthened(starts: date, size: int) -> date:
    """The last day of a course of `size` days of classes, when the break falls inside it."""
    end = starts + timedelta(days=size - 1)
    gap = spring(end.year)
    return end + timedelta(days=days(gap)) if starts < gap[0] <= end else end
