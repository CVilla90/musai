"""Course activity date suggestions and previews based on the saved activity mappings."""

from collections import Counter
from datetime import date, datetime, time, timedelta
import re

from pydantic import BaseModel, Field, model_validator
from sqlmodel import select

from musai.coursedates import breaks, store
from musai.coursedates.plan import (PLANNED, SKIPPED, ActivityPlan, CoursePlan,
                                    dated_activity)
from musai.grading.weights import LOCAL, UNASSIGNED
from musai.models import Activity, LateActivityWindow, Partial, Semester
from musai.moodle_spaces import course_host
from musai.sega_periods import PERIODS, evaluation_label, normalized

TERM_WEEKS = {"semester": 15, "four_month": 16, "trimester": 12}
TERM_LABELS = {"semester": "Semester", "four_month": "Four-month term", "trimester": "Trimester"}
UNIT_MINUTES = {"day": 1440, "hour": 60, "minute": 1}
PERIOD_LABELS = ("Partial 1", "Partial 2", "Ordinary Final Exam", "Make-up Exam", "Proficiency Exam")


class DateError(ValueError):
    pass


class LatePolicy(BaseModel):
    enabled: bool = False
    minutes: int | None = Field(None, ge=1, le=1440 * 60)
    base: int = Field(80, ge=0, le=100)
    opens: datetime | None = None
    ends: datetime | None = None

    def dates(self, due: datetime, course_end: date) -> tuple[datetime, datetime]:
        opens = self.opens or due
        close = self.ends or (due + timedelta(minutes=self.minutes) if self.minutes
                              else datetime.combine(course_end, time(23, 59)))
        return opens, close

    def availability(self, due: datetime, course_end: date) -> tuple[datetime, datetime] | None:
        if not self.enabled:
            return None
        opens, close = self.dates(due, course_end)
        if any(value.tzinfo or value.second or value.microsecond for value in (opens, close)):
            raise ValueError("Use local course dates and whole minutes.")
        if opens < due:
            raise ValueError("The late window cannot start before the original deadline.")
        if (self.opens or self.ends) and close <= opens:
            raise ValueError("The late window must close after it opens.")
        return (opens, close) if close > opens else None


class Window(BaseModel):
    opens: datetime
    closes: datetime
    exam_opens: datetime | None = None
    exam_closes: datetime | None = None
    late: LatePolicy | None = None

    @model_validator(mode="after")
    def check(self):
        dates = (self.opens, self.closes, self.exam_opens, self.exam_closes)
        if any(value and (value.tzinfo or value.second or value.microsecond) for value in dates):
            raise ValueError("Use local course dates and whole minutes.")
        if self.opens >= self.closes:
            raise ValueError("Each period must close after it opens.")
        if (self.exam_opens is None) != (self.exam_closes is None):
            raise ValueError("Enter both exam times or leave both blank.")
        if self.exam_opens and not self.opens <= self.exam_opens < self.exam_closes <= self.closes:
            raise ValueError("The exam must fit inside the grading period.")
        return self


class ActivityDates(BaseModel):
    """One activity's own dates, apart from its period's window (the owner, December 19, 2026).

    `None` is a date field left off in Moodle. A plan read from Moodle gives one to every activity
    whose dates differ from its period's; a change asked for one activity makes one. Moving the
    period moves these by the same amount, so each activity keeps its difference (`carry`).
    """
    period: str
    exam: bool = False
    opens: datetime | None = None
    closes: datetime | None = None

    @model_validator(mode="after")
    def check(self):
        if any(value and (value.tzinfo or value.second or value.microsecond) for value in (self.opens, self.closes)):
            raise ValueError("Use local course dates and whole minutes.")
        if self.opens and self.closes and self.opens >= self.closes:
            raise ValueError("An activity must close after it opens.")
        return self


class ActivityGrading(BaseModel):
    """One activity MUS+AI grades on its own (task 23 step 6C): when it closes (`at` None) or at `at`,
    never before it closes. Only in Moodle and MUS+AI: SEGA takes grades only from a whole period."""
    period: str
    at: datetime | None = None

    @model_validator(mode="after")
    def check(self):
        if self.at and (self.at.tzinfo or self.at.second or self.at.microsecond):
            raise ValueError("Use local course dates and whole minutes.")
        return self


class Schedule(BaseModel):
    starts: date
    ends: date
    term: str = "semester"
    exam_minutes: int = Field(0, ge=0, le=1440 * 60)
    late: LatePolicy = Field(default_factory=LatePolicy)
    scheduled_grading: bool = False
    auto_sega: bool = False
    #: The periods scheduled grading covers, in plan order; None is every period (as every plan saved
    #: before December 20, 2026); [] is none, only `graded_activities`. Set from the chat ("grade
    #: Parcial 2 when it closes").
    grading_periods: list[str] | None = None
    #: Single activities graded on their own, by Moodle cmid ("grade the Unit 3 forum when it closes").
    graded_activities: dict[str, ActivityGrading] = Field(default_factory=dict)
    windows: dict[str, Window]
    #: Activities with their own dates, by Moodle cmid. Older saved plans have none.
    activities: dict[str, ActivityDates] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check(self):
        if self.auto_sega and not self.scheduled_grading:
            raise ValueError("Enable scheduled grading before scheduling SEGA uploads.")
        if self.grading_periods is not None and ((not self.grading_periods and not self.graded_activities)
                                                 or len(set(self.grading_periods)) != len(self.grading_periods)
                                                 or set(self.grading_periods) - set(self.windows)):
            raise ValueError("Choose grading periods in this course for scheduled grading.")
        if self.graded_activities and (not self.scheduled_grading or any(
                item.period not in self.windows for item in self.graded_activities.values())):
            raise ValueError("Choose activities in this course for scheduled grading.")
        if self.auto_sega and self.grading_periods == []:
            raise ValueError("Choose a grading period to save to SEGA: SEGA takes a whole period.")
        if self.term not in TERM_WEEKS or not 3 <= (self.ends - self.starts).days <= 366:
            raise ValueError("Choose a course end within one year of its start.")
        end = datetime.combine(self.ends, time(23, 59))
        for key, window in self.windows.items():
            if key in PERIODS[3:]:
                if window.opens <= end:
                    raise ValueError("Special exams must start after the regular course ends.")
            elif window.opens.date() < self.starts or window.closes > end:
                raise ValueError("Regular grading periods must fit inside the course dates.")
            else:
                (window.late or self.late).availability(window.closes, self.ends)
        return self


def duration(value, unit):
    try:
        return int(value) * UNIT_MINUTES[unit]
    except (KeyError, TypeError, ValueError):
        raise DateError("Enter a duration in days, hours, or minutes.") from None


def duration_fields(value):
    for unit, minutes in UNIT_MINUTES.items():
        if value % minutes == 0:
            return value // minutes, unit
    return value, "minute"


def definitions(sess, course):
    partials = list(sess.exec(select(Partial).where(Partial.course_id == course.id).order_by(Partial.id)))
    codes = Counter(evaluation_label(part.sega_evaluacion) for part in partials)
    keys = {part.id: code if code in PERIODS and codes[code] == 1 else str(part.id)
            for part in partials if (code := evaluation_label(part.sega_evaluacion))
            and not (code in PERIODS[3:] and codes[code] > 1)}
    descriptions = [{"key": code, "label": label, "special": index >= 3}
                    for index, (code, label) in enumerate(zip(PERIODS, PERIOD_LABELS))
                    if codes[code] < 2]
    for part in partials:
        key = keys.get(part.id)
        if key not in PERIODS and key:
            descriptions.insert(-2, {"key": key, "label": part.name, "special": False, "custom": True})
    return descriptions, keys


def suggested(starts, ends, term, exam_minutes, late, definitions):
    if term not in TERM_WEEKS:
        raise DateError("Choose a term length.")
    ends = ends or breaks.lengthened(starts, 7 * TERM_WEEKS[term])
    gap = breaks.inside(starts, ends)  # weeks without classes: they make no period shorter, and none closes in them
    days = (ends - starts).days + 1 - breaks.days(gap)
    ordinary = [period["key"] for period in definitions if not period["special"]]
    if days < max(len(ordinary), 4) or days > 367:
        raise DateError("Choose a course end within one year of its start.")
    weeks, spare_days = divmod(days, 7)
    block, extra = divmod(weeks, len(ordinary))
    if not block:
        block, extra = divmod(days, len(ordinary))
        block_sizes = [block + (index < extra) for index in range(len(ordinary))]
    else:
        block_sizes = [7 * (block + (index < extra)) for index in range(len(ordinary))]
        block_sizes[-1] += spare_days
    windows = {}
    cursor = starts
    regular = zip(ordinary, block_sizes)
    special = [(key, cursor_add) for key, cursor_add in zip(PERIODS[3:], (8, 15))
               if any(period["key"] == key for period in definitions)]
    for key, size in [*regular, *[(key, 7) for key, _ in special]]:
        if key in PERIODS[3:]:
            cursor = ends + timedelta(days=dict(special)[key])
        last = breaks.last_day(cursor, size, gap if key not in PERIODS[3:] else None)
        opens = datetime.combine(cursor, time.min)
        closes = datetime.combine(last, time(23, 59))
        exam_opens = None
        if exam_minutes:
            span = timedelta(minutes=exam_minutes - (exam_minutes % 1440 == 0))
            exam_opens = max(opens, closes - span)
            if gap and gap[0] <= exam_opens.date() <= gap[1]:
                exam_opens = datetime.combine(gap[1] + timedelta(days=1), time.min)
        windows[key] = Window(opens=opens, closes=closes, exam_opens=exam_opens,
                              exam_closes=closes if exam_opens else None)
        cursor = last + timedelta(days=1)
    return Schedule(starts=starts, ends=ends, term=term, exam_minutes=exam_minutes, late=late, windows=windows)


def edges(window, exam: bool) -> tuple:
    """`(opens, closes)` an activity of this window takes: the exam's for an exam activity."""
    return (window.exam_opens, window.exam_closes) if exam else (window.opens, window.closes)


def overtaken(schedule: Schedule, dated: dict) -> list[str]:
    """The activities graded on their own at a set time that this plan's dates would close after: their
    run would be skipped, so the plan must not be saved that way (Codex's review of 6C, December 20, 2026).
    `dated` is `dated_activities`."""
    if not schedule.scheduled_grading:
        return []
    out = []
    for cmid, choice in schedule.graded_activities.items():
        info, window = dated.get(cmid), schedule.windows.get(choice.period)
        if choice.at is None or not info or window is None:
            continue
        own = schedule.activities.get(cmid)
        closes = own.closes if own and own.period == choice.period else edges(window, info["exam"])[1]
        if closes and choice.at < closes:
            out.append(cmid)
    return sorted(out)


def never_graded(schedule: Schedule, dated: dict) -> list[str]:
    """The activities graded on their own when they close that this plan leaves without a closing date."""
    if not schedule.scheduled_grading:
        return []
    out = []
    for cmid, choice in schedule.graded_activities.items():
        info, window = dated.get(cmid), schedule.windows.get(choice.period)
        if choice.at is None and info and window is not None:
            own = schedule.activities.get(cmid)
            if not (own.closes if own and own.period == choice.period else edges(window, info["exam"])[1]):
                out.append(cmid)
    return sorted(out)


#: The Dates page's refusal; the chat names the activities instead.
LATE_OPEN = "Late work is already open in a period you changed, so it can't change until it closes."
OVERTAKEN = ("A new close would come after the time set to grade an activity on its own, so it would never be "
             "graded. Ask the Course Assistant for a later time or to grade it when it closes, then change these dates.")


#: A first day moved further than this is a new term, even when something of the old one was still open.
NEW_TERM = timedelta(weeks=8)


def carry(base: Schedule, new: Schedule) -> Schedule:
    """`new` with `base`'s activity dates moved by what their periods' windows moved.

    When a window moves (both ends by the same amount), each of its activities moves by that amount.
    When only one end changes, an activity on that end follows it, and one inside the old window
    stays inside the new one; an activity outside the old window keeps its dates. When the new window
    is in another term (no day in common, or `NEW_TERM` later), each activity keeps its place counted from the
    start of its period, whatever the new length (`_in_new_window`). `new`'s own activity dates are
    replaced: a change asked for one activity is applied after this.
    """
    out = {}
    for cmid, own in base.activities.items():
        old, now = base.windows.get(own.period), new.windows.get(own.period)
        if not old or not now:
            out[cmid] = own
            continue
        # An exam follows its period's exam window, or the period itself when it has none.
        exam = own.exam and None not in (*edges(old, True), *edges(now, True))
        (a0, a1), (b0, b1) = edges(old, exam), edges(now, exam)
        if (a0, a1) == (b0, b1):
            out[cmid] = own
            continue
        opens, closes = own.opens, own.closes
        if b0 - a0 == b1 - a1:
            delta = b0 - a0
            opens, closes = opens and opens + delta, closes and closes + delta
        elif _another_term((a0, a1), (b0, b1)):
            opens, closes = _in_new_window(own, (a0, a1), (b0, b1))
        else:
            if opens and (opens == a0 or a0 <= opens < b0 <= a1):
                opens = b0
            if closes and (closes == a1 or a0 <= b1 < closes <= a1):
                closes = b1
        if opens and closes and opens >= closes:
            raise DateError("That change would make an activity close before it opens. Change that activity's "
                            "dates first.")
        out[cmid] = own.model_copy(update={"opens": opens, "closes": closes})
    return _grading_times(base, _grading_choice(base, new.model_copy(update={"activities": out})))


def _another_term(old: tuple, new: tuple) -> bool:
    return new[0] > old[1] or new[1] < old[0] or new[0] - old[0] > NEW_TERM


def _grading_times(base: Schedule, new: Schedule) -> Schedule:
    """In a new term, the time to grade one activity on its own stays as long after its close as it was.
    Last term's time would refuse the whole change (`overtaken`). A shorter move still asks the professor."""
    moved = {}
    for cmid, choice in new.graded_activities.items():
        before, after = base.windows.get(choice.period), new.windows.get(choice.period)
        if not choice.at or base.graded_activities.get(cmid) != choice or not before or not after \
                or not _another_term((before.opens, before.closes), (after.opens, after.closes)):
            continue
        own, now = base.activities.get(cmid), new.activities.get(cmid)
        delta = now.closes - own.closes if own and now and own.closes and now.closes else after.closes - before.closes
        moved[cmid] = choice.model_copy(update={"at": choice.at + delta})
    return new.model_copy(update={"graded_activities": {**new.graded_activities, **moved}}) if moved else new


def _in_new_window(own: ActivityDates, old: tuple, new: tuple) -> tuple:
    """`(opens, closes)` of an activity whose period jumped to another part of the calendar with a different
    length. Homework of the third week stays in the third week. An exam with no exam window of its own keeps
    its distance to the period's end instead. What no longer fits a shorter period ends with it."""
    (a0, a1), (b0, b1) = old, new
    delta = (b1 - a1) if own.exam else (b0 - a0)
    opens, closes = own.opens and own.opens + delta, own.closes and own.closes + delta
    if own.opens == a0:
        opens = b0
    if own.closes == a1 and own.opens in (None, a0):
        closes = b1  # it had the whole period, or only a due date on its last day
    if own.exam and opens and opens < b0:
        opens = b0
    if closes and closes > b1 and own.closes <= a1:
        length = closes - opens if opens else None
        closes = b1
        if opens and opens >= closes:
            opens = max(b0, closes - length)
    return opens, closes


def kept_grading(schedule: Schedule) -> Schedule:
    """The chosen grading periods and activities the plan still has. With nothing left, scheduled grading
    turns off: never on for every period. With only activities left, SEGA is off (it takes whole periods)."""
    activities = {cmid: item for cmid, item in schedule.graded_activities.items() if item.period in schedule.windows}
    if schedule.grading_periods is None:
        return schedule.model_copy(update={"graded_activities": activities})
    kept = [key for key in schedule.grading_periods if key in schedule.windows]
    if kept or activities:
        return schedule.model_copy(update={"grading_periods": kept, "graded_activities": activities,
                                           "auto_sega": schedule.auto_sega and bool(kept)})
    return schedule.model_copy(update={"scheduled_grading": False, "auto_sega": False, "grading_periods": None,
                                       "graded_activities": {}})


def _grading_choice(base: Schedule, new: Schedule) -> Schedule:
    """The Dates page has one switch for scheduled grading. While it stays on, the periods chosen in the
    chat stay chosen: a plan saved there never grades more periods than were asked for."""
    if not new.scheduled_grading:
        return new.model_copy(update={"grading_periods": None, "auto_sega": False, "graded_activities": {}})
    if not base.scheduled_grading:
        return new
    # The page's form knows neither the chosen periods nor the activities graded on their own.
    kept = {}
    if new.grading_periods is None and base.grading_periods is not None:
        kept["grading_periods"] = base.grading_periods
    if not new.graded_activities and base.graded_activities:
        kept["graded_activities"] = base.graded_activities
    return kept_grading(new.model_copy(update=kept)) if kept else new


def dated_activities(sess, course, keys) -> dict:
    """`{cmid: {"period", "exam", "name"}}`: the activities a date plan can date, for the chat's
    single-activity changes (the same list Moodle's dates are read for)."""
    from musai.coursedates import current as moodle_dates

    targets = {item["cmid"] for item in moodle_dates.targets(sess, course)}
    out = {}
    for activity in sess.exec(select(Activity).where(Activity.course_id == course.id)):
        cmid, key = str(activity.moodle_cmid or ""), keys.get(activity.partial_id)
        if cmid in targets and key:
            out[cmid] = {"period": key, "exam": activity.category == "exam" or key in PERIODS[3:],
                         "name": activity.name}
    return out


def load(sess, course, terms):
    return load_with_source(sess, course, terms)[0]


def load_with_source(sess, course, terms):
    """`(schedule, source)`: the saved plan ("saved"), else the dates Moodle holds now ("moodle"),
    else MUS+AI's suggested calendar ("suggested"). The owner's decision, December 19, 2026: with
    no saved plan, start from Moodle's dates (`coursedates.current`)."""
    from musai.coursedates import current as moodle_dates

    previous = store.load(sess, course, sess.get(Semester, course.semester_id))
    if previous.get("date_editor"):
        current = Schedule.model_validate(previous["date_editor"])
        fresh = suggested(current.starts, current.ends, current.term, current.exam_minutes, current.late, terms)
        return kept_grading(current.model_copy(update={"windows": {key: current.windows.get(key, window)
                                                                    for key, window in fresh.windows.items()}})), "saved"
    fallback = suggested(date.fromisoformat(previous["starts"]), date.fromisoformat(previous["ends"]), "semester",
                         0, LatePolicy(), terms)
    data = moodle_dates.stored(sess, course)
    from_moodle = moodle_dates.schedule(sess, course, terms, data, fallback) if data else None
    return (from_moodle, "moodle") if from_moodle else (fallback, "suggested")


def policy(form, prefix="", *, default_minutes=None):
    length = form.get(prefix + "late_duration")
    opens = form.get(prefix + "late_opens") if form.get(prefix + "late_opens_suggested") != "yes" else None
    ends = form.get(prefix + "late_ends") if form.get(prefix + "late_ends_suggested") != "yes" else None
    return LatePolicy(enabled=form.get(prefix + "late_enabled") == "yes",
                      minutes=duration(length, form.get(prefix + "late_unit", "day")) if length else default_minutes,
                      base=form.get(prefix + "late_base") or 80,
                      opens=opens or None, ends=ends or None)


def parse(form, terms, *, recalculate=False):
    start = date.fromisoformat(form.get("starts") or "")
    end = date.fromisoformat(form["ends"]) if form.get("ends") else None
    if "exam_days" in form:
        exam = duration(form["exam_days"], "day") if form.get("suggest_exams") == "yes" else 0
    else:
        exam = duration(form.get("exam_duration", 0), form.get("exam_unit", "day"))
    late = policy(form)
    if recalculate and end and end <= start:
        end = None  # last term's last day, still in the form: the term's length gives the new one
    current = suggested(start, end, form.get("term", "semester"), exam, late, terms)
    scheduled_grading = form.get("scheduled_grading") == "yes"
    current = current.model_copy(update={"scheduled_grading": scheduled_grading,
                                         "auto_sega": scheduled_grading and form.get("auto_sega") == "yes"})
    if recalculate:
        return current
    windows = {}
    for key, original in current.windows.items():
        prefix = f"period_{key}_"
        if prefix + "opens" not in form:
            windows[key] = original
            continue
        late_override = (policy(form, prefix, default_minutes=late.minutes)
                         if key not in PERIODS[3:] and (
                             form.get(prefix + "late_inherits") == "no" or form.get(prefix + "override") == "yes"
                         ) else None)
        windows[key] = Window(
            opens=form.get(prefix + "opens"), closes=form.get(prefix + "closes"),
            exam_opens=form.get(prefix + "exam_opens") or None,
            exam_closes=form.get(prefix + "exam_closes") or None, late=late_override,
        )
    return Schedule.model_validate(current.model_dump() | {"windows": windows})


def approval(sess, course, schedule, plan, late, runs):
    """The seal on a reviewed date plan: the course, its saved plan row, the plan, every Moodle write,
    the late windows and the scheduled runs. Shared by the Dates page and the chat (task 23 step 2)."""
    from dataclasses import asdict
    import hmac
    import json

    from musai.config import settings
    from musai.models import CourseSchedule

    row = sess.exec(select(CourseSchedule).where(CourseSchedule.course_id == course.id)).first()
    payload = [course.id, course.professor_id, course.moodle_course_id, course_host(course),
               row.updated_at if row else None, schedule.model_dump(mode="json"),
               [asdict(activity) for activity in plan.writable], late, runs]
    body = json.dumps(payload, sort_keys=True, default=str).encode()
    return hmac.digest(settings.session_secret.encode(), b"dates-review:" + body, "sha256").hex()


def within_scheduled_work(sess, schedule):
    """While the owner's "Scheduled work" switch is off, a date plan schedules nothing.

    Late extensions open later, on their own, and scheduled grading runs later too; both are
    switched off in the plan, so the preview, the approval and the saved plan all agree.
    """
    from musai import scheduled_work

    if scheduled_work.enabled(sess):
        return schedule
    return schedule.model_copy(update={
        "late": schedule.late.model_copy(update={"enabled": False}),
        "scheduled_grading": False, "auto_sega": False, "grading_periods": None, "graded_activities": {},
        "windows": {key: window.model_copy(update={"late": window.late.model_copy(update={"enabled": False})})
                    if window.late is not None else window for key, window in schedule.windows.items()},
    })


def error_message(exc):
    """The professor-facing sentence for a refused date plan (the Dates page and the chat)."""
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        if first["type"] == "value_error" and first.get("ctx", {}).get("error"):
            return str(first["ctx"]["error"])
        return "Check the course dates and durations."
    return str(exc) if isinstance(exc, DateError) else "Check the course dates and durations."


#: Every sentence the editor sends a page or the chat (validation refusals and the preview's
#: exclusions), for the Spanish audit; the templates can then show them all with `msg()`.
WORDS = (
    "Activity unavailable for date changes.", "Exam dates left as they are.", "This resource has no activity dates.",
    "This Moodle activity has no supported date fields.", "Use local course dates and whole minutes.",
    "Each period must close after it opens.", "Enter both exam times or leave both blank.",
    "The exam must fit inside the grading period.", "An activity must close after it opens.",
    "Enable scheduled grading before scheduling SEGA uploads.", "Choose a course end within one year of its start.",
    "Special exams must start after the regular course ends.",
    "Regular grading periods must fit inside the course dates.",
    "The late window cannot start before the original deadline.", "The late window must close after it opens.",
    "Enter a duration in days, hours, or minutes.", "Choose a term length.", "Choose a grading period in this course.",
    "Choose a grading period to set its exam times.",
    "Choose term and exam length for the whole course and late extensions for regular periods.",
    "Enter Dates settings as named values.", "Check the course dates and durations.",
    "That change would make an activity close before it opens. Change that activity's dates first.", OVERTAKEN,
    LATE_OPEN,
)


def _late_differs(waiting, rule) -> bool:
    """Whether the late window waiting to open is not what the plan now says. Late work grades by that window, so
    a new base or an end to late work must reach it even when Moodle already holds the activity's dates."""
    from musai.coursedates.late_windows import _utc

    if rule is None:
        return waiting is not None
    due, close = (_utc(datetime.fromisoformat(rule[name])) for name in ("due", "close"))
    if close <= datetime.utcnow():
        return False
    return waiting is None or (waiting.base, waiting.due_at, waiting.closes_at) != (rule["base"], due, close)


def late_already_open(sess, course, before, after, keys) -> bool:
    """Whether `after` changes the late work of a period whose late window is open: that one runs to its end."""
    partials = {activity.partial_id for activity in sess.exec(
        select(Activity).join(LateActivityWindow, LateActivityWindow.activity_id == Activity.id).where(
            LateActivityWindow.course_id == course.id, LateActivityWindow.state == "open",
            LateActivityWindow.closes_at > datetime.utcnow()))}
    for key in {keys.get(partial_id) for partial_id in partials} & set(before.windows) & set(after.windows):
        if (before.windows[key].late or before.late) != (after.windows[key].late or after.late):
            return True
    return False


def preview(sess, course, schedule, keys):
    from musai.grading.ingest import protected_activity_ids

    snap = store.snapshot(sess, course.id)
    plan = CoursePlan(idc=str(course.moodle_course_id or ""))
    late_targets = {}
    if (not snap or str(snap.get("idc")) != plan.idc or snap.get("moodle_host") != course_host(course)):
        return plan, late_targets, False
    activities = list(sess.exec(select(Activity).where(Activity.course_id == course.id)))
    by_cmid = {str(act.moodle_cmid): act for act in activities if act.moodle_cmid}
    duplicates = Counter(str(act.moodle_cmid) for act in activities if act.moodle_cmid)
    seen = Counter(str(act.get("cmid")) for sec in snap["sections"] for act in sec["activities"])
    protected = protected_activity_ids(sess, course.id)
    protected.update(sess.exec(select(LateActivityWindow.activity_id).where(
        LateActivityWindow.course_id == course.id, LateActivityWindow.state == "open",
        LateActivityWindow.closes_at > datetime.utcnow())))
    waiting = {window.activity_id: window for window in sess.exec(select(LateActivityWindow).where(
        LateActivityWindow.course_id == course.id, LateActivityWindow.state == "waiting"))}
    rearm = set()
    for section in snap["sections"]:
        for item in section["activities"]:
            cmid = str(item.get("cmid") or "")
            activity = by_cmid.get(cmid)
            if not activity or activity.moodle_modname == LOCAL or activity.category == UNASSIGNED:
                continue
            key = keys.get(activity.partial_id)
            window = schedule.windows.get(key)
            if not window:
                continue
            base = dict(cmid=cmid, modname=item.get("modname"), name=activity.name,
                        section=section["section"], tab_label=section["name"], period=key)
            exam = activity.category == "exam" or key in PERIODS[3:]
            own = schedule.activities.get(cmid)
            own = own if own and own.period == key else None
            start, end = (own.opens, own.closes) if own else edges(window, exam)
            if (not cmid.isdigit() or seen[cmid] != 1 or duplicates[cmid] != 1
                    or item.get("modname") != activity.moodle_modname or section.get("hidden")
                    or activity.id in protected):
                plan.activities.append(ActivityPlan(**base, status=SKIPPED, note="Activity unavailable for date changes."))
                continue
            if not own and not start:
                plan.activities.append(ActivityPlan(**base, status=SKIPPED, note="Exam dates left as they are."))
                continue
            chosen = window.late or schedule.late
            available = (chosen.availability(end, schedule.ends)
                         if end and not exam and activity.moodle_modname == "assign" else None)
            change = dated_activity(base, start, end, include_optional=("cutoffdate",) if available else ())
            if available and change.status == PLANNED:
                opens_late, close = available
                late_targets[activity.id] = {"period": activity.partial_id, "due": end.isoformat(),
                                            "opens": opens_late.isoformat(), "close": close.isoformat(),
                                            "base": chosen.base, "cmid": cmid, "name": activity.name,
                                            "section": section["section"], "tab": section["name"]}
            if change.status == PLANNED and _late_differs(waiting.get(activity.id), late_targets.get(activity.id)):
                rearm.add(cmid)
            plan.activities.append(change)
    # Activities that already hold these dates in Moodle are not written; the rest carry the dates
    # they were read with, so the writer refuses one that changed in Moodle since.
    from musai.coursedates import current as moodle_dates

    moodle_dates.compare(plan, moodle_dates.stored(sess, course), rewrite=rearm)
    unchanged = {item.cmid for item in plan.activities if item.note == moodle_dates.ALREADY_SET}
    late_targets = {key: value for key, value in late_targets.items() if value["cmid"] not in unchanged}
    return plan, late_targets, True


_REQUEST = re.compile(r"^(?:open|abre|schedule|programa)\s+(.+?)\s+(?:on|from|el|del)\s+(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?"
                      r"\s+(?:(?:and\s+(?:finish|close|end)(?:\s+it)?\s+on)|(?:y\s+(?:cierra|termina)(?:lo)?\s+el)|(?:to|al))"
                      r"\s+(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?[.!]?$", re.I)


def assistant_request(prompt):
    heading, colon, fields = prompt.partition(":")
    if colon and normalized(heading) in {"DATES", "FECHAS"}:
        return fields
    match = _REQUEST.fullmatch(" ".join(prompt.strip().split()))
    if not match:
        return None
    name, opens, start_time, closes, end_time = match.groups()
    return normalized(name), opens + "T" + (start_time or "00:00"), closes + "T" + (end_time or "23:59")


def assistant_update(current, request, definitions):
    if isinstance(request, str):
        return _assistant_fields(current, request, definitions)
    name, opens, closes = request
    matches = [item for item in definitions if name in {normalized(item["key"]), normalized(item["label"])}]
    if len(matches) != 1:
        raise DateError("Choose a grading period in this course.")
    item = matches[0]
    old = current.windows[item["key"]]
    begin, end = datetime.fromisoformat(opens), datetime.fromisoformat(closes)
    exam_start, exam_end = None, None
    if old.exam_opens:
        exam_start = max(begin, end - (old.exam_closes - old.exam_opens))
        exam_end = end
    replacement = Window(opens=begin, closes=end, exam_opens=exam_start, exam_closes=exam_end, late=old.late)
    return Schedule.model_validate(current.model_dump() | {"windows": current.windows | {item["key"]: replacement}})


_DATE_FIELDS = {
    "START": "start", "INICIO": "start", "END": "end", "FIN": "end",
    "TERM": "term", "CICLO": "term", "EXAM": "exam", "EXAMEN": "exam",
    "PERIOD": "period", "PERIODO": "period", "LATE": "late", "PRORROGA": "late",
    "BASE": "base", "EXAM OPENS": "exam_opens", "ABRE EXAMEN": "exam_opens",
    "EXAM CLOSES": "exam_closes", "CIERRA EXAMEN": "exam_closes",
}


def _named_minutes(value):
    match = re.fullmatch(r"(\d+)\s*(DAYS?|DIAS?|HOURS?|HORAS?|MINUTES?|MINUTOS?)", normalized(value))
    if not match:
        raise DateError("Enter a duration in days, hours, or minutes.")
    number, unit = match.groups()
    return duration(number, "day" if unit.startswith("D") else "hour" if unit.startswith("H") else "minute")


def _assistant_fields(current, request, definitions):
    fields = {}
    for line in re.split(r"[;\n]", request.strip()):
        key, equals, value = line.partition("=")
        key = _DATE_FIELDS.get(normalized(key))
        if not equals or key is None or key in fields:
            raise DateError("Enter Dates settings as named values.")
        fields[key] = value.strip()

    late_enabled = fields.get("late")
    late = current.late
    if "period" in fields:
        name = normalized(fields["period"])
        matches = [item for item in definitions if name in {normalized(item["key"]), normalized(item["label"])}]
        if len(matches) != 1:
            raise DateError("Choose a grading period in this course.")
        key = matches[0]["key"]
        old = current.windows[key]
        late = old.late or current.late
    else:
        key = None
        old = None
    if late_enabled is not None or "base" in fields:
        mode = normalized(late_enabled or "")
        minutes = None if mode in {"COURSE END", "FIN DE CLASES"} else (
            _named_minutes(late_enabled) if mode and mode not in {"OFF", "NO"} else late.minutes)
        late = LatePolicy(enabled=(mode not in {"OFF", "NO"}) if mode else late.enabled,
                          minutes=minutes, base=fields.get("base", late.base),
                          opens=late.opens, ends=late.ends)

    if key:
        if "term" in fields or "exam" in fields or (matches[0]["special"] and ("late" in fields or "base" in fields)):
            raise DateError("Choose term and exam length for the whole course and late extensions for regular periods.")
        if "start" in fields or "end" in fields:
            begin = fields.get("start", old.opens.isoformat())
            end = fields.get("end", old.closes.isoformat())
            if len(end) == 10:
                end += "T23:59"
            current = assistant_update(current, (normalized(key), begin, end), definitions)
        window = current.windows[key]
        adjustment = {}
        for field in ("exam_opens", "exam_closes"):
            if field in fields:
                adjustment[field] = None if normalized(fields[field]) in {"OFF", "NO", "0"} else fields[field]
        if "late" in fields or "base" in fields:
            adjustment["late"] = late
        return Schedule.model_validate(current.model_dump() | {"windows": current.windows | {
            key: Window.model_validate(window.model_dump() | adjustment)}})
    if "exam_opens" in fields or "exam_closes" in fields:
        raise DateError("Choose a grading period to set its exam times.")
    term_aliases = {"SEMESTRE": "semester", "CUATRIMESTRE": "four_month", "TRIMESTRE": "trimester",
                    "FOUR-MONTH TERM": "four_month"}
    term = fields.get("term", current.term)
    term = term_aliases.get(normalized(term), term.lower())
    if {"start", "end", "term", "exam"} & fields.keys():
        start = date.fromisoformat(fields["start"]) if "start" in fields else current.starts
        end = date.fromisoformat(fields["end"]) if "end" in fields else (
            None if "start" in fields or "term" in fields else current.ends)
        exam = (0 if fields["exam"] == "0" else _named_minutes(fields["exam"])) if "exam" in fields else current.exam_minutes
        updated = suggested(start, end, term, exam, late, definitions)
        return updated.model_copy(update={"scheduled_grading": current.scheduled_grading, "auto_sega": current.auto_sega,
                                          "grading_periods": current.grading_periods,
                                          "graded_activities": current.graded_activities})
    return Schedule.model_validate(current.model_dump() | {"late": late})
