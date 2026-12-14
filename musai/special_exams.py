"""Store and match the professor's latest checked SEGA exam registrations."""

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlmodel import Session, select

from musai.config import settings
from musai.mapping import sega_group_code
from musai.models import Course
from musai.moodle_spaces import course_host
from musai.sega_periods import normalized

KIND = "sega_exam_registrations"
STALE_AFTER_SECONDS = 8 * 60
FACETS = ("subject", "group", "level", "major", "space", "faculty", "period")
FILTERS = (*FACETS, "registrations", "sort")
_FCCF_GROUP = re.compile(r"([1-9]\d?)(AD|ED|EF|MH)-[A-Z]")


def board_url(*, semester_id=None, filters=None, refresh_job_id=None):
    query = {"semester_id": semester_id, **(filters or {}), "refresh_job_id": refresh_job_id}
    encoded = urlencode({key: value for key, value in query.items() if value})
    return "/special-exams" + (f"?{encoded}" if encoded else "")


def course_board_url(course):
    return board_url(
        semester_id=course.semester_id,
        filters={"group": sega_group_code(course.sega_group_label or course.group_code), "subject": course.subject},
    )


def records(snapshot):
    return json.loads(snapshot.exams_json) if snapshot else []


def merge(previous, current, *, at):
    old_by_key = {exam["key"]: exam for exam in previous}
    merged = []
    for exam in current:
        last = old_by_key.get(exam["key"], {})
        if exam["students"] is None:
            merged.append({**exam, "students": last.get("students", []),
                           "roster_checked_at": last.get("roster_checked_at"), "current": False, "removed": 0})
            continue
        confirmed = last.get("roster_checked_at")
        previous_ids = {student["matricula"] for student in last.get("students", [])}
        current_ids = {student["matricula"] for student in exam["students"]}
        merged.append({
            **exam, "current": True, "roster_checked_at": at.isoformat(),
            "removed": len(previous_ids - current_ids) if confirmed else 0,
            "students": [{**student, "new": bool(confirmed and student["matricula"] not in previous_ids)}
                         for student in exam["students"]],
        })
    return merged


def match_courses(sess: Session, professor_id, semester_id, exams):
    """Link exact subject/group matches only when the schedule and local course are unambiguous."""
    candidates = defaultdict(list)
    for course in sess.exec(select(Course).where(Course.professor_id == professor_id,
                                                 Course.semester_id == semester_id,
                                                 Course.moodle_env == "prod")):
        ident = (normalized(course.subject), normalized(sega_group_code(course.sega_group_label or course.group_code)))
        candidates[ident].append(course)
    remote_groups = defaultdict(set)
    for exam in exams:
        remote_groups[normalized(exam["subject"]), normalized(exam["group"])].add(exam["group_id"])
    result = {}
    for exam in exams:
        ident = normalized(exam["subject"]), normalized(exam["group"])
        matches = candidates[ident]
        if len(matches) == 1 and len(remote_groups[ident]) == 1:
            result[exam["key"]] = matches[0]
    return result


def prepare_rows(exams, matches):
    for exam in exams:
        course = matches.get(exam["key"])
        # SEGA supplies the faculty but no major or course level. Decode only the known FCCF convention.
        is_fccf = normalized(exam["faculty"]) in {"FEFYCD", "FCCF"}
        group = _FCCF_GROUP.fullmatch(normalized(exam["group"])) if is_fccf else None
        exam.update(
            course_id=course.id if course else None,
            level=group[1] if group else str(course.level) if course and course.level else "",
            major=f"L{group[2]}" if group else "",
            space=(course_host(course) if course else "") or "unavailable",
            count=len(exam["students"]) if exam["current"] else None,
            new_count=sum(bool(student.get("new")) for student in exam["students"]) if exam["current"] else 0,
            date_label=datetime.fromisoformat(exam["date"]).strftime("%d/%m/%Y"),
            checked_label=display_checked_at(exam["roster_checked_at"]) if exam["roster_checked_at"] else None,
        )
    return exams


def facet_options(exams):
    return {
        name: sorted({exam[name] for exam in exams if exam[name]},
                     key=int if name == "level" else normalized)
        for name in FACETS
    }


def select_rows(exams, filters, *, today):
    def date_order(exam):
        past = exam["date"] < today
        scheduled = datetime.fromisoformat(f'{exam["date"]}T{exam["starts"]}')
        minutes = scheduled.toordinal() * 1440 + scheduled.hour * 60 + scheduled.minute
        return past, -minutes if past else minutes, normalized(exam["group"]), exam["key"]

    sort_keys = {
        "date": lambda exam: (),
        "students": lambda exam: (exam["count"] is None, -(exam["count"] or 0)),
        "new": lambda exam: (exam["count"] is None, -exam["new_count"]),
        "level": lambda exam: (not exam["level"], int(exam["level"] or 0)),
        "major": lambda exam: (not exam["major"], exam["major"]),
        "space": lambda exam: (exam["space"] == "unavailable", exam["space"]),
        "subject": lambda exam: (normalized(exam["subject"]),),
        "group": lambda exam: (normalized(exam["group"]),),
    }
    sort_by = sort_keys.get(filters["sort"], sort_keys["date"])
    registration_tests = {
        "registered": lambda exam: bool(exam["count"]),
        "new": lambda exam: bool(exam["new_count"]),
        "empty": lambda exam: exam["count"] == 0,
        "unchecked": lambda exam: exam["count"] is None,
    }
    registration_test = registration_tests.get(filters["registrations"], lambda exam: True)
    active = {key: normalized(filters[key]) for key in FACETS if filters[key]}
    return sorted(
        (exam for exam in exams if registration_test(exam)
         and all(normalized(exam[key]) == value for key, value in active.items())),
        key=lambda exam: (*sort_by(exam), *date_order(exam)),
    )


def display_checked_at(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    try:
        zone = ZoneInfo(settings.timezone)
    except ZoneInfoNotFoundError:
        zone = timezone.utc
    return value.replace(tzinfo=timezone.utc).astimezone(zone).strftime("%d/%m/%Y %H:%M")
