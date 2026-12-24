"""The Scheduled and History tabs of a course (the owner's three-tab workspace, December 22, 2026).

Scheduled lists what MUS+AI will do on its own (`coursedates.upcoming`) and takes a task off the list after a
second, distinct confirmation. Changing one is asked in the Course Assistant, whose card is the approval.
History tells what was done (`assistant.course_history`). Neither page starts work or writes to Moodle or SEGA.
"""

import hmac
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from musai import i18n, scheduled_work
from musai.assistant import course_history
from musai.config import settings
from musai.coursedates import upcoming
from musai.db import engine
from musai.models import Course, Professor
from musai.moodle_spaces import capacitacion_access
from musai.professors import courses_owned_by
from musai.semesters import campus_time
from musai.web.app import templates
from musai.web.deps import owned_course
from musai.web.language import current

router = APIRouter(prefix="/courses/{course_id}")

_PRIVATE = {"Cache-Control": "private, no-store"}
SPANS = (7, 30, 90, course_history.MAX_DAYS)
#: The most lines one History page shows. Beyond it, the filters narrow the list.
LINES = 150

#: The color of each kind of task: the hue of the tab where that work lives.
HUES = {upcoming.PERIOD: 140, upcoming.ACTIVITY: 185, upcoming.LATE_GRADES: 100, upcoming.LATE: 295,
        upcoming.MESSAGE: 330}
#: What "Change" writes in the chat's box, for the professor to finish. Nothing is sent by itself.
ASK = {
    upcoming.PERIOD: "About the scheduled grading of {name}:",
    upcoming.ACTIVITY: "About the scheduled grading of the activity “{name}”:",
    upcoming.LATE_GRADES: "About the scheduled grading of {name}:",
    upcoming.LATE: "About late work in {name}:",
    upcoming.MESSAGE: "Change the scheduled message “{name}”:",
}
EXAMPLES = ("Grade each partial on its own when it closes.",
            "Accept late work in Partial 1 for 3 days, worth 80%.",
            "When Partial 2 opens, send everyone a friendly reminder.",
            "Which activities close this week?")
WORDS = (*ASK.values(), *EXAMPLES)


def _csrf(professor_id: int, course_id: int) -> str:
    return hmac.digest(settings.session_secret.encode(), f"schedule:{professor_id}:{course_id}".encode(), "sha256").hex()


def _ask(course: Course, text: str) -> str:
    """The chat with `text` already in its box. After the #, so it never reaches the server or a log."""
    return f"/courses/{course.id}#ask={quote(text)}"


def _change(task: upcoming.Task, lang: str) -> str:
    words = i18n.catalogue(lang).get(i18n.norm(ASK[task.kind]), ASK[task.kind])
    return _ask(task.course, words.format(name=task.name) + " ")


def _courses(sess: Session, professor: Professor, course: Course, everywhere: bool) -> list[Course]:
    if not everywhere:
        return [course]
    allowed = capacitacion_access(professor, sess)
    return [other for other in courses_owned_by(sess, professor.id, semester_id=course.semester_id)
            if other.moodle_env != "staging" or allowed]


@router.get("/scheduled", response_class=HTMLResponse)
def scheduled(request: Request, course_id: int, everywhere: str = "", kind: str = "", sort: str = "",
              removed: str = "", error: str = ""):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        mine = {other.id for other in _courses(sess, professor, course, everywhere == "1")}
        found = [task for task in upcoming.tasks(sess, professor, None if everywhere == "1" else course)
                 if task.course.id in mine]
        on = scheduled_work.enabled(sess)
    shown = [task for task in found if not kind or task.kind == kind]
    if sort == "last":
        shown.reverse()
    today, lang = campus_time(datetime.utcnow()).date(), current(request)
    examples = [i18n.translate(text, lang) for text in EXAMPLES]
    return templates.TemplateResponse(request, "course_scheduled.html", {
        "request": request, "course": course, "tasks": shown, "hidden_tasks": len(found) - len(shown),
        "everywhere": everywhere == "1", "kind": kind if kind in upcoming.KINDS else "", "sort": sort, "on": on,
        "hues": HUES, "change": lambda task: _change(task, lang), "ask": lambda text: _ask(course, text),
        "examples": examples, "today": today, "removed": removed[:120],
        "error": error if error in upcoming.WORDS else "", "csrfs": {task.course.id: _csrf(professor.id, task.course.id) for task in shown},
    }, headers=_PRIVATE)


@router.post("/scheduled/remove")
def remove_scheduled(request: Request, course_id: int, task: str = Form(...), csrf: str = Form(...),
                     confirmed: str = Form("")):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload the page and try again.")
        if confirmed != "yes":
            raise HTTPException(409, "Confirm before removing scheduled work.")
        error, gone = upcoming.remove(sess, professor, course, task)
    query = {"error": error} if error else {"removed": gone["name"]}
    return RedirectResponse(f"/courses/{course_id}/scheduled?{urlencode(query)}", status_code=303, headers=_PRIVATE)


@router.get("/history", response_class=HTMLResponse)
def history(request: Request, course_id: int, everywhere: str = "", kind: str = "", days: int = 30):
    days = days if days in SPANS else 30
    kind = kind if kind in course_history.HUES else ""
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        lines = []
        for other in _courses(sess, professor, course, everywhere == "1"):
            told = course_history.events(sess, other, days) + course_history.stopped(sess, other, professor.email, days)
            told.sort(key=lambda event: event.when, reverse=True)
            lines += [(event, other) for event in course_history.together(told) if not kind or event.kind == kind]
    lines.sort(key=lambda line: line[0].when, reverse=True)
    by_day: list[tuple] = []
    for event, other in lines[:LINES]:
        when = campus_time(event.when)
        if not by_day or by_day[-1][0] != when.date():
            by_day.append((when.date(), []))
        by_day[-1][1].append({"event": event, "course": other, "time": when.strftime("%H:%M")})
    today = campus_time(datetime.utcnow()).date()
    return templates.TemplateResponse(request, "course_history.html", {
        "request": request, "course": course, "by_day": by_day, "more": max(0, len(lines) - LINES),
        "everywhere": everywhere == "1", "kind": kind, "days": days, "spans": SPANS,
        "hues": course_history.HUES, "labels": course_history.LABELS, "today": today,
        "yesterday": today - timedelta(days=1),
    }, headers=_PRIVATE)
