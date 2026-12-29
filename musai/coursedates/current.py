"""Each activity's current Moodle dates, and a date plan that starts from them (task 23 step 2).

The owner's decision, December 19, 2026: with no saved date plan, a date change starts from the
dates Moodle holds now, not from MUS+AI's suggested calendar. The live test that day showed why:
"make the make-up exam close a day earlier" on 1-LED-A would also have moved 30 activities in other
periods to a calendar nobody chose. The suggested calendar stays a reference.

Three parts:

- `read` opens each dated activity's own settings form (the authoritative reading, see
  docs/operations/COURSE_EDITING.md) with the date writer's own field reader, and never saves.
- `schedule` turns those readings into a plan: each period's window is what most of its activities
  hold. A period nobody dated keeps the suggested window.
- `compare` (used by `editor.preview`) marks an activity that already holds the planned dates as
  unchanged, and gives every planned write the dates it was read with, so the writer refuses an
  activity whose dates changed in Moodle since.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Callable, Optional

from sqlmodel import select

from musai.coursedates import store
from musai.coursedates.plan import MOD_DATES

#: A chat date turn reads Moodle again when the stored reading is older than this.
FRESH_FOR = timedelta(hours=2)

ALREADY_SET = "Already has these dates in Moodle."
READING = "Reading the current dates from Moodle…"
STILL_READING = "Still reading the current dates from Moodle…"

#: Sentences this module hands to the chat and the Dates page, for the translation audit.
WORDS = (ALREADY_SET, READING, STILL_READING, "Read the course from Moodle on the Activities page first.",
         "Moodle could not be read. Try again in a moment.")


# ── reading ───────────────────────────────────────────────────────────────────

def targets(sess, course) -> list[dict]:
    """`[{cmid, modname}]`: the dated activities a date plan could write, from the last course read."""
    from musai.grading.weights import LOCAL, UNASSIGNED
    from musai.models import Activity

    snap = store.snapshot(sess, course.id)
    if not snap:
        return []
    mapped = {str(act.moodle_cmid): act for act in sess.exec(select(Activity).where(Activity.course_id == course.id))
              if act.moodle_cmid and act.partial_id and act.moodle_modname != LOCAL and act.category != UNASSIGNED}
    seen = Counter(str(item.get("cmid")) for section in snap["sections"] for item in section["activities"])
    out = []
    for section in snap["sections"]:
        if section.get("hidden"):
            continue
        for item in section["activities"]:
            cmid, modname = str(item.get("cmid") or ""), item.get("modname")
            spec = MOD_DATES.get(modname or "")
            if (cmid.isdigit() and seen[cmid] == 1 and cmid in mapped and spec is not None
                    and (spec.open_field or spec.close_fields) and mapped[cmid].moodle_modname == modname):
                out.append({"cmid": cmid, "modname": modname})
    return out


def read(*, idc: str, host: str, identity, items: list[dict],
         on_item: Optional[Callable[[int, int], None]] = None) -> dict:
    """`{cmid: {"modname", "fields": {field: raw}}}` or `{cmid: {"modname", "error"}}`. Read-only.

    `raw` is what the writer's `_READ_FIELD_JS` returns (enabled flag, date parts, the minute and
    hour options this form can hold). Nothing is clicked and no save button is ever pressed.
    """
    from playwright.sync_api import sync_playwright

    from musai.automation._loop import ensure_subprocess_capable_loop
    from musai.automation.moodle_direct import open_course

    ensure_subprocess_capable_loop()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1400, "height": 1000})
        try:
            page = ctx.new_page()
            return read_on(page, open_course(page, host=host, idc=idc, identity=identity), idc, items, on_item)
        finally:
            ctx.close()
            browser.close()


def read_on(page, origin: str, idc: str, items: list[dict], on_item=None) -> dict:
    """`read`, in a page already signed in to the course."""
    from musai.automation._log import describe_exception
    from musai.coursedates.forms import Screen, Sheet

    out: dict = {}
    host = origin.removeprefix("https://")
    sheet, screen = Sheet(page, host), Screen(page, host)
    for index, item in enumerate(items, 1):
        spec = MOD_DATES[item["modname"]]
        fields = [name for name in (spec.open_field, *spec.close_fields, *spec.optional_fields) if name]
        try:
            # The form's fields are in the server's HTML: nothing else of the page is needed to read them.
            # Measured live December 19, 2026: 55 activities in 445 s when the browser loaded each page.
            form = sheet if sheet.open(item["cmid"]) else screen
            if form is screen:
                screen.look(item["cmid"])
            ident = form.identity()
            if (str(ident.get("course")) != str(idc) or str(ident.get("update") or "") != item["cmid"]
                    or (ident.get("modulename") and ident["modulename"] != item["modname"])):
                raise RuntimeError("Moodle opened a different activity.")
            out[item["cmid"]] = {"modname": item["modname"],
                                 "fields": {name: form.read(name) for name in fields}}
        except Exception as exc:  # one unreadable activity does not stop the others
            out[item["cmid"]] = {"modname": item["modname"], "error": describe_exception(exc)[:200]}
        if on_item:
            on_item(index, len(items))
    return out


def save(sess, course, readings: dict, *, at: Optional[datetime] = None) -> None:
    from musai.moodle_spaces import course_host

    store.save_settings(sess, course.id, moodle_dates={
        "read_at": (at or datetime.utcnow()).isoformat(timespec="seconds"),
        "idc": str(course.moodle_course_id), "host": course_host(course), "activities": readings})


def stored(sess, course) -> Optional[dict]:
    """The last reading for this course's current Moodle course, or None."""
    from musai.moodle_spaces import course_host

    data = store.load(sess, course).get("moodle_dates")
    if (not data or data.get("idc") != str(course.moodle_course_id) or data.get("host") != course_host(course)
            or not isinstance(data.get("activities"), dict)):
        return None
    return data


def is_fresh(data: Optional[dict], *, now: Optional[datetime] = None) -> bool:
    if not data:
        return False
    try:
        read_at = datetime.fromisoformat(data["read_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return (now or datetime.utcnow()) - read_at <= FRESH_FOR


def refresh(professor, course, *, on_step: Callable[[str], None] = lambda message: None) -> Optional[str]:
    """Read and store this course's current dates. None on success, else the reason in English."""
    from sqlmodel import Session

    from musai.automation.credentials import CredentialsMissing, resolve_for_professor
    from musai.db import engine
    from musai.moodle_spaces import PORTAL, course_host

    with Session(engine, expire_on_commit=False) as sess:
        items = targets(sess, course)
    if not items:
        return "Read the course from Moodle on the Activities page first."
    host = course_host(course)
    if not host or host == PORTAL:
        return "Dates can't be changed through MUS+AI for this course yet."
    try:
        identity = resolve_for_professor(professor, system="moodle")
    except CredentialsMissing:
        return "Save your Moodle login in Settings and try again."
    on_step(READING)
    try:
        readings = read(idc=str(course.moodle_course_id), host=host, identity=identity, items=items,
                        on_item=lambda done, total: on_step(STILL_READING) if done % 10 == 0 and done < total else None)
    except Exception:  # sign-in or course not reachable
        return "Moodle could not be read. Try again in a moment."
    with Session(engine, expire_on_commit=False) as sess:
        save(sess, course, readings)
    return None


# ── from readings to a plan ───────────────────────────────────────────────────

def _when(raw: Optional[dict]) -> Optional[datetime]:
    from musai.coursedates.apply import _as_datetime

    return _as_datetime(raw)


def window_dates(reading: dict) -> tuple[Optional[datetime], Optional[datetime]]:
    """`(opens, closes)` of one reading, by the fields the plan writes for its type."""
    spec = MOD_DATES.get(reading.get("modname") or "")
    fields = reading.get("fields") or {}
    if spec is None or reading.get("error"):
        return None, None
    opens = _when(fields.get(spec.open_field)) if spec.open_field else None
    closes = _when(fields.get(spec.close_fields[0])) if spec.close_fields else None
    return opens, closes


def _most_common(pairs: list) -> Optional[tuple]:
    pairs = [pair for pair in pairs if pair[0] and pair[1] and pair[0] < pair[1]]
    if not pairs:
        return None
    counts = Counter(pairs)
    best = max(counts.values())
    return min(pair for pair, count in counts.items() if count == best)  # ties: the earliest


def _span(pairs: list) -> Optional[tuple]:
    """From the first opening to the last close, when no window is shared by more than half of these activities:
    weekly homework made the first week the whole period, so "grade Parcial 1 when it closes" meant after a week."""
    full = [pair for pair in pairs if pair[0] and pair[1] and pair[0] < pair[1]]
    if len(full) < 2 or 2 * max(Counter(full).values()) > len(full):
        return None
    return min(pair[0] for pair in full), max(pair[1] for pair in full)


def _window_pair(pairs: list, fallback: tuple) -> Optional[tuple]:
    """The window most of these activities hold, or the one they span (`_span`). When none has both dates
    (openings left off in Moodle, say), the most common date of each end, the other end from `fallback`;
    activities that differ keep their own dates, so the plan still holds what Moodle holds (Codex, December 19)."""
    full = _span(pairs) or _most_common(pairs)
    if full or not pairs:
        return full
    opens = Counter(pair[0] for pair in pairs if pair[0])
    closes = Counter(pair[1] for pair in pairs if pair[1])
    if not opens and not closes:
        return None
    first = lambda counts: min(day for day, count in counts.items() if count == max(counts.values()))  # noqa: E731
    o, c = (first(opens) if opens else None), (first(closes) if closes else None)
    if o is None:
        o = fallback[0] if fallback[0] and fallback[0] < c else c - timedelta(days=7)
    if c is None:
        c = fallback[1] if fallback[1] and fallback[1] > o else o + timedelta(days=7)
    return (o, c) if o < c else (o, o + timedelta(days=7))


def schedule(sess, course, definitions: list[dict], data: dict, fallback):
    """The plan Moodle holds now, or None when the readings cannot make a valid one.

    Each period's window is the dates most of its activities have; an exam window likewise from its
    exam activities. A period with no dated activity keeps `fallback`'s window. The course runs from
    the first regular opening to the last regular closing. Every activity whose dates differ from its
    window's (a date left off included) keeps them as its own (`editor.ActivityDates`), so the plan
    holds exactly what Moodle holds and moving a period moves each activity by the same amount.
    """
    from musai.coursedates import editor
    from musai.models import Activity
    from musai.sega_periods import PERIODS

    _, keys = editor.definitions(sess, course)
    by_cmid = {str(act.moodle_cmid): act for act in sess.exec(select(Activity).where(Activity.course_id == course.id))
               if act.moodle_cmid}
    regular: dict[str, list] = {}
    exam: dict[str, list] = {}
    read: list[tuple] = []
    for cmid, reading in data["activities"].items():
        activity = by_cmid.get(str(cmid))
        key = keys.get(activity.partial_id) if activity else None
        if key not in fallback.windows:
            continue
        pair = window_dates(reading)
        is_exam = activity.category == "exam" or key in PERIODS[3:]
        (exam if is_exam else regular).setdefault(key, []).append(pair)
        if _has_date_fields(reading):
            read.append((str(cmid), key, is_exam, pair, reading))
    windows, unread = {}, []
    for key, suggested in fallback.windows.items():
        normal = _window_pair(regular.get(key, []), editor.edges(suggested, False))
        test = _window_pair(exam.get(key, []), (suggested.exam_opens, suggested.exam_closes)
                            if suggested.exam_opens else editor.edges(suggested, False))
        if normal is None and test is None:
            windows[key] = suggested
            unread.append(key)
            continue
        opens, closes = normal or test
        if test:
            opens, closes = min(opens, test[0]), max(closes, test[1])
        windows[key] = editor.Window(opens=opens, closes=closes, exam_opens=test[0] if test else None,
                                     exam_closes=test[1] if test else None)
    if len(unread) == len(windows):
        return None
    dated = [key for key in windows if key not in unread and key not in PERIODS[3:]]
    if dated and max(windows[key].closes for key in dated).date() < fallback.starts:
        # Last term's dates in a course of this one: a period nobody dated goes back to that term too.
        # Else the plan would start last term and end in this one, and no new first day would fit it.
        back = min(windows[key].opens.date() - fallback.windows[key].opens.date() for key in dated)
        for key in unread:
            if key not in PERIODS[3:]:
                window = fallback.windows[key]
                windows[key] = editor.Window(opens=window.opens + back, closes=window.closes + back)
    ordinary = [windows[key] for key in windows if key not in PERIODS[3:]]
    if not ordinary:
        return None
    starts, ends = min(w.opens for w in ordinary).date(), max(w.closes for w in ordinary).date()
    # A special exam nobody dated yet goes after the course, as the suggested calendar places it
    # (8 and 15 days after the end, a week long), so it cannot fall inside the regular periods.
    for key, after in zip(PERIODS[3:], (8, 15)):
        if key in unread:
            opens = datetime.combine(ends + timedelta(days=after), datetime.min.time())
            windows[key] = editor.Window(opens=opens, closes=opens + timedelta(days=6, hours=23, minutes=59))
    own = {}
    for cmid, key, is_exam, pair, reading in read:
        if key in unread or _holds(reading, editor.edges(windows[key], is_exam)):
            continue
        try:
            own[cmid] = editor.ActivityDates(period=key, exam=is_exam, opens=pair[0], closes=pair[1])
        except ValueError:
            continue  # closes before it opens in Moodle: the period's dates would set it right
    try:
        return editor.Schedule(starts=starts, ends=ends, term=fallback.term, exam_minutes=0, late=fallback.late,
                               windows=windows, activities=own)
    except ValueError:
        return None


def _holds(reading: dict, pair: tuple) -> bool:
    """The activity holds `pair` as the writer would set it (snapped to its form's menus, as 23:59 is
    23:55 on an assignment): then it follows its window and needs no dates of its own."""
    from musai.coursedates.apply import _same, _snap

    spec = MOD_DATES[reading["modname"]]
    fields = reading["fields"]
    wanted = ((spec.open_field, pair[0]), *(((spec.close_fields[0], pair[1]),) if spec.close_fields else ()))
    return all(_same(fields[name], when is not None, _snap(fields[name], when) if when else None)
               for name, when in wanted if name)


def _has_date_fields(reading: dict) -> bool:
    """The reading has every field the plan writes for its type (each on or off)."""
    spec = MOD_DATES.get(reading.get("modname") or "")
    fields = reading.get("fields") or {}
    if spec is None or reading.get("error"):
        return False
    wanted = [name for name in (spec.open_field, *spec.close_fields[:1]) if name]
    return bool(wanted) and all(name in fields for name in wanted)


# ── comparing a plan with the readings ────────────────────────────────────────

def compare(plan, data: Optional[dict], *, rewrite=()) -> None:
    """Mark planned activities that already hold their dates; seal the rest with the dates read.

    In place, on `editor.preview`'s plan. An unchanged activity is left out of the writes (status
    SKIPPED with `ALREADY_SET`), so the chat's counts and the Dates job see only real changes. A
    write keeps `expected_dates`: the writer refuses it if Moodle no longer holds what was read.
    `rewrite` holds the cmids written even when nothing changes, so their dates are verified again.
    """
    from musai.coursedates.apply import _same, _snap
    from musai.coursedates.plan import PLANNED, SKIPPED

    readings = (data or {}).get("activities") or {}
    for item in plan.activities:
        reading = readings.get(str(item.cmid))
        if item.status != PLANNED or not reading or reading.get("error"):
            continue
        fields = reading.get("fields") or {}
        if any(change.field not in fields for change in item.changes):
            continue
        if str(item.cmid) not in rewrite and all(_same(fields[c.field], c.enable, _snap(fields[c.field], c.when)) for c in item.changes):
            item.status, item.note = SKIPPED, ALREADY_SET
            continue
        item.expected_dates = {c.field: (_when(fields[c.field]),) for c in item.changes}


def record_written(sess, course, plan, verified: set, wrote: Optional[dict] = None) -> None:
    """After a Dates job: the stored readings take the dates just written and verified. `wrote` is `{cmid: {field:
    ISO date or None}}`, what the writer changed: a cut-off that moved or went with its due date is only there."""
    from musai.coursedates.apply import _snap

    data = stored(sess, course)
    if not data:
        return
    readings = data["activities"]
    for item in plan.writable:
        reading = readings.get(str(item.cmid))
        if str(item.cmid) not in verified or not reading or reading.get("error"):
            continue
        planned = {change.field: change.when if change.enable else None for change in item.changes}
        carried = {name: when and datetime.fromisoformat(when)
                   for name, when in ((wrote or {}).get(str(item.cmid)) or {}).items() if name not in planned}
        for name, when in (planned | carried).items():
            raw = dict((reading.get("fields") or {}).get(name) or {})
            if not raw:
                continue
            when = _snap(raw, when) if when else None
            raw["enabled"] = when is not None
            if when:
                raw.update(day=when.day, month=when.month, year=when.year, hour=when.hour, minute=when.minute)
            reading.setdefault("fields", {})[name] = raw
    store.save_settings(sess, course.id, moodle_dates=data)
