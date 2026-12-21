"""Task 23 step 8A: whole-course backups through the chat, and the list of the professor's backups.

"Back up this course", "haz un respaldo del curso": a card naming the course, then Approve starts the
Management page's own backup job (`transfer.run_backup`, with the professor's own Moodle account), and its
receipt and download link appear in the chat. A backup changes nothing in the course, so one Approve is
enough (the owner, December 21, 2026). A backup of ONE activity stays with the content proposer.

"What backups do I have?" is a question: the reader's `course_backups` tool answers it from `archives`. The
list is descriptive because the owner's courses differ in subject, level and group (his decision, December
21, 2026): each archive names its course's subject, level, group, semester and Moodle space, when it was made
and how many activities it holds. Step 8B restores from the same list.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from musai.assistant.course_gradebook import turn as _turn
from musai.config import settings

NO_IDC = "{group} has no Moodle course id. Map your courses again from the dashboard, then ask again."
NO_LOGIN = "MUS+AI has no Moodle password saved for you. Save it in Settings, then ask again."
UNAVAILABLE = "Backups and restores aren't available for this course yet."
NO_SPACE = "MUS+AI does not know which Moodle space {group} is on. Map your courses again from the dashboard, then ask again."
MOVED = ("This course's Moodle mapping changed after the card was offered. Nothing was started. "
         "Ask the Course Assistant again.")
GONE = "This backup was already started. Ask the Course Assistant again for another one."
RUNNING = "A backup of this course is already running. Its progress is below."
OFFER = ("**Back up {group} · {subject}.** Moodle makes a copy of the course's content, without student data, "
         "and MUS+AI keeps it for you to download or restore later. Nothing in the course changes.")

WORDS = (UNAVAILABLE, NO_IDC, NO_LOGIN, NO_SPACE, MOVED, GONE, RUNNING, OFFER, "See the backups", "Start the backup")

#: Approving the card and starting its job happen once, even from two tabs.
_START = threading.Lock()

#: A Moodle backup file MUS+AI downloaded: `…-course-<Moodle course id>-…mbz`. Files the professor uploaded
#: start with a timestamp (`transfer._UPLOADED`) and are not offered here.
_COURSE_ID = re.compile(r"-course-(\d+)-")
_UPLOADED = re.compile(r"^\d+_")
LISTED = 50


def _seal(course_id: int, professor_id: int, chat_job: int, target: dict) -> str:
    message = f"course-backup:{course_id}:{professor_id}:{chat_job}:{target.get('idc')}@{target.get('host')}".encode()
    return hmac.digest(settings.session_secret.encode(), message, "sha256").hex()


def propose(*, professor, course, lang: str, chat_job: int) -> dict:
    """The card for a backup of this whole course. Nothing starts here."""
    from musai import i18n, transfer
    from musai.moodle_spaces import dates_and_gradebook

    def turn(text: str, memo: str, **extra) -> dict:
        return {**_turn(text, memo, lang, **extra), "route": "backup"}

    if not str(course.moodle_course_id or "").strip().isdigit():
        return turn(i18n.translate(NO_IDC, lang, group=course.group_code), "Could not offer a backup: no Moodle id.")
    if not dates_and_gradebook(professor, course):  # the Management page's own rule, so Approve never refuses it
        return turn(i18n.translate(UNAVAILABLE, lang), "Said backups are unavailable for this course.")
    try:
        transfer.identity_for(professor)
    except transfer.TransferRefused:
        return turn(i18n.translate(NO_LOGIN, lang), "Could not offer a backup: no Moodle password saved.")
    # The card is for this Moodle course on this space; approval and the job's start both check it still is.
    target = transfer.target_of(course)
    if not target["host"]:
        return turn(i18n.translate(NO_SPACE, lang, group=course.group_code), "Could not offer a backup: no Moodle space.")
    card = {"group": course.group_code, "subject": course.subject, "target": target,
            "approval": _seal(course.id, professor.id, chat_job, target), "started": None}
    text = i18n.translate(OFFER, lang, group=course.group_code, subject=course.subject)
    return turn(text, f"Offered a backup of {course.group_code}, not started.", backup=card,
                link=(f"/courses/{course.id}/transfer", "See the backups", False))


def check(professor, course, chat_job: int, card: dict) -> str:
    """"" when the card can still start its backup, else why not (English, for `msg()`)."""
    from musai import transfer

    if not card or card.get("started") or not isinstance(card.get("approval"), str):
        return GONE
    target = card.get("target") or {}
    if not hmac.compare_digest(card["approval"].encode(), _seal(course.id, professor.id, chat_job, target).encode()):
        return GONE
    if target != transfer.target_of(course):
        return MOVED
    return ""


def start(professor, course, chat_job: int, begin) -> tuple[str, int | None]:
    """Start the backup the card offers: `(error, backup job)`. `begin(target)` starts the Management page's job
    for the card's Moodle course and space (the job refuses if the mapping changes before it runs) and returns its id. Under `_START` the turn is read again, so a second tab gets the same job, never a second
    backup. A backup of this course already running is returned instead of a new one."""
    from musai import jobs

    with _START:
        job = jobs.get(chat_job, owner=professor.email) or {}
        result = job.get("result") or {}
        card = result.get("backup") or {}
        if card.get("started"):
            return "", card["started"]
        error = check(professor, course, chat_job, card)
        if error:
            return error, None
        running = jobs.running_for(professor.email, jobs.COURSE_BACKUP, target=course.id)
        backup_job = running["id"] if running else begin(card["target"])
        memo = str((result.get("proposal") or {}).get("memo") or "").replace(", not started.", ", started.", 1)
        jobs.update(chat_job, result={"backup": {**card, "started": backup_job},
                                      "proposal": {**(result.get("proposal") or {}), "memo": memo}})
        return (RUNNING if running else ""), backup_job


# ── the list ──────────────────────────────────────────────────────────────────

_MANIFESTS: dict[tuple[str, int, int], dict] = {}
_MANIFESTS_LOCK = threading.Lock()


def _manifest(path: Path) -> dict:
    """`inspect_mbz`, kept per file version: reading one takes about half a second."""
    from musai.automation.backup import inspect_mbz

    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _MANIFESTS_LOCK:
        if key in _MANIFESTS:
            return _MANIFESTS[key]
    manifest = inspect_mbz(path)
    with _MANIFESTS_LOCK:
        _MANIFESTS[key] = manifest
    return manifest


def _utc(stamp) -> datetime | None:
    """A Unix time as naive UTC, or None when it is missing or not plausible."""
    try:
        moment = datetime.fromtimestamp(float(stamp), timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment if moment.year >= 2000 else None


def _host(wwwroot: str | None) -> str:
    from urllib.parse import urlparse

    return (urlparse(wwwroot or "").hostname or "").lower()


def archives(professor) -> list[dict]:
    """The whole-course backups MUS+AI made for this professor, newest first, each described by its course.

    Only archives that can be restored anywhere are listed: readable, and saying they carry no student data
    (a teacher account's backups never do). An archive is tied to the professor's course with the same Moodle
    course id on the same Moodle space, and only when the evidence agrees (Codex, December 21, 2026): the file
    name and the archive name the same course id, the archive names its space, and every course of the
    professor's that matches has the same group and subject. Otherwise, or when MUS+AI no longer has that
    course, the archive's own Moodle name is shown.
    """
    from sqlmodel import Session, select

    from musai import transfer
    from musai.coursedates.scheduled_grading import local_time
    from musai.db import ro_engine
    from musai.models import Course, Semester
    from musai.moodle_spaces import course_host

    with Session(ro_engine) as sess:
        courses = list(sess.exec(select(Course).where(Course.professor_id == professor.id)))
        semesters = {semester.id: semester.name for semester in sess.exec(select(Semester))}
    by_id: dict[str, list] = {}
    for course in courses:
        if str(course.moodle_course_id or "").isdigit():
            by_id.setdefault(str(course.moodle_course_id), []).append(course)
    rows = []
    for path in transfer.upload_dir(professor).glob("*.mbz"):
        found = _COURSE_ID.search(path.name)
        if _UPLOADED.match(path.name) or not found:
            continue
        manifest = _manifest(path)
        if not manifest.get("ok") or manifest.get("includes_users") is not False:
            continue
        host = _host(manifest.get("wwwroot"))
        agrees = bool(host) and str(manifest.get("course_id") or "") == found[1]
        matches = [course for course in by_id.get(found[1], []) if agrees and course_host(course) == host]
        # The same Moodle course in two semesters of MUS+AI: the newest one describes it, when they agree.
        same = len({(course.group_code, course.subject) for course in matches}) == 1
        course = max(matches, key=lambda item: item.id) if matches and same else None
        made = _utc(manifest.get("backup_date")) or _utc(path.stat().st_mtime)
        rows.append({
            "file": path.name,
            "course_id": course.id if course else None,
            "group": course.group_code if course else None,
            "subject": course.subject if course else None,
            "level": course.level if course else None,
            "semester": semesters.get(course.semester_id) if course else None,
            "moodle_space": host or None,
            "moodle_name": manifest.get("fullname"),
            "made_at": local_time(made),
            "activities": manifest.get("activities"),
            "mb": round((manifest.get("bytes") or 0) / 1_048_576, 1),
            "_sort": made,
        })
    rows.sort(key=lambda row: row["_sort"], reverse=True)
    for row in rows:
        row.pop("_sort")
    return rows


def summary(row: dict) -> str:
    """One line per backup for the reader: group and subject (or Moodle's name), semester, when, activities, size."""
    course = " · ".join(str(part) for part in (row.get("group"), row.get("subject")) if part) or row.get("moodle_name") \
        or "unknown course"
    semester = f" · semester {row['semester']}" if row.get("semester") else ""
    return (f"{course}{semester} · made {row['made_at']} · {row.get('activities') or 0} activities · "
            f"{row.get('mb') or 0} MB")
