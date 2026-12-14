"""Read aggregate attempt counts from Moodle without retrieving student work."""

import re
from datetime import datetime
from urllib.parse import urlencode

from playwright.sync_api import Error as BrowserError, sync_playwright
from sqlalchemy import update
from sqlmodel import Session, select

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation import moodle_direct
from musai.automation.moodle_direct import MoodleSourceError, open_course, open_page
from musai.grading.activity_grader import InventoryRefused
from musai.models import Activity, ActivityGradingStatus, Course
from musai.moodle_spaces import PORTAL, course_host
from musai.sega_periods import normalized
from musai.special_exams import display_checked_at

STATE_LABELS = {
    "needs_grading": "Needs grading",
    "fully_graded": "Fully graded",
    "no_submissions": "No submissions",
    "unchecked": "Status unavailable",
}

_QUIZ_ATTEMPTS = r"""() => {
  const table = document.querySelector('table#attempts') ||
    document.querySelector('tbody a[href*="/mod/quiz/review.php?attempt="]')?.closest('table');
  const headers = table?.tHead?.rows[0]?.cells || [];
  const heading = index => headers[index]?.innerText.trim() || '';
  const statusIndex = [...headers].findIndex((_, index) => /^(Status|State|Estado)$/i.test(heading(index)));
  const gradeIndex = [...headers].findIndex((_, index) => /^(Grade|Calificaci[oó]n)\s*\//i.test(heading(index)));
  const rows = [...(table?.tBodies || [])].flatMap(body => [...body.rows]).flatMap(row => {
    const link = row.querySelector('a[href*="/mod/quiz/review.php?attempt="]');
    if (!link) return [];
    const state = row.cells[statusIndex]?.cloneNode(true);
    state?.querySelectorAll('button').forEach(button => button.remove());
    return [{id: new URL(link.href).searchParams.get('attempt'),
      status: state?.textContent.trim() || '',
      grade: row.cells[gradeIndex]?.innerText.trim() || ''}];
  });
  return {rows, paginated: !!document.querySelector('.pagination a[href*="page="]'),
    total: document.querySelector('.quizattemptcounts')?.innerText.trim() || ''};
}"""


def binding(course, activity):
    return (course_host(course), str(course.moodle_course_id or ""), activity.moodle_cmid, activity.moodle_modname)


def can_check(course, activity):
    host, course_id, cmid, module = binding(course, activity)
    return bool(host and host != PORTAL and course_id and cmid and module in {"quiz", "assign"})


def _state(submitted, graded):
    if submitted == 0:
        return "no_submissions"
    return "fully_graded" if submitted == graded else "needs_grading"


def for_course(sess, course, records):
    saved = {item.activity_id: item for item in sess.exec(select(ActivityGradingStatus)
             .join(Activity, Activity.id == ActivityGradingStatus.activity_id)
             .where(Activity.course_id == course.id))}
    for row in records:
        activity = row["activity"]
        item = saved.get(activity.id)
        row["status_checkable"] = can_check(course, activity) and row["method"] != "ungraded"
        row["status"] = "unchecked"
        if row["status_checkable"] and item and binding(course, activity) == (
                item.moodle_host, item.moodle_course_id, item.moodle_cmid, item.moodle_modname):
            row.update(status=_state(item.submitted, item.graded), submitted=item.submitted, graded=item.graded,
                       status_checked_at=display_checked_at(item.checked_at))
    return records


def quiz_counts(report):
    total = re.fullmatch(r"(?:Attempts|Intentos)\s*:\s*(\d+)(?:\s*\([^)]+\))?", report["total"], re.IGNORECASE)
    rows = report["rows"]
    if (not total or report["paginated"] or int(total[1]) != len(rows)
            or any(not str(row["id"] or "").isdigit() for row in rows)
            or len({row["id"] for row in rows}) != len(rows)):
        raise InventoryRefused("Moodle did not provide the complete quiz attempt list.")
    finished = {"FINISHED", "FINALIZADO", "TERMINADO"}
    unfinished = {"IN PROGRESS", "NEVER SUBMITTED", "OVERDUE", "ABANDONED", "EN CURSO",
                  "NUNCA ENVIADO", "VENCIDO", "ABANDONADO"}
    pending = {"REQUIRES GRADING", "NOT YET GRADED", "REQUIERE CALIFICACION", "SIN CALIFICAR"}
    submitted = graded = 0
    for row in rows:
        state = normalized(row["status"])
        if state in unfinished:
            continue
        if state not in finished:
            raise InventoryRefused("Moodle returned an unrecognized attempt state.")
        submitted += 1
        grade = row["grade"]
        if re.fullmatch(r"-?\d+(?:[,.]\d+)?", grade):
            graded += 1
        elif normalized(grade) not in pending:
            raise InventoryRefused("Moodle did not identify the grading state of a finished attempt.")
    return submitted, graded


def assignment_counts(summary):
    counts = {normalized(label): value for label, value in summary.items()}
    values = []
    for labels in (("SUBMITTED", "ENVIADOS", "ENVIADAS"),
                   ("NEEDS GRADING", "REQUIERE CALIFICACION", "PENDIENTES DE CALIFICAR")):
        match = [counts[label] for label in labels if label in counts]
        if len(match) != 1 or not match[0].isdigit():
            raise InventoryRefused("Moodle did not provide the assignment submission and grading totals.")
        values.append(int(match[0]))
    submitted, pending = values
    if pending > submitted:
        raise InventoryRefused("Moodle returned inconsistent assignment grading totals.")
    return submitted, submitted - pending


def _read_on_page(page, origin, course, activity):
    if activity.moodle_modname == "quiz":
        query = urlencode({"id": activity.moodle_cmid, "mode": "overview", "attempts": "all_with", "group": 0,
                           "pagesize": 1000, "onlygraded": 0, "slotmarks": 0, "lang": "en"})
        path = f"/mod/quiz/report.php?{query}"
    else:
        path = f"/mod/assign/view.php?id={activity.moodle_cmid}&lang=en"
    open_page(page, origin + path, origin=origin)
    if page.locator(f"body.cmid-{activity.moodle_cmid}.course-{course.moodle_course_id}").count() != 1:
        raise InventoryRefused("Moodle opened a different activity.")
    if activity.moodle_modname == "quiz":
        return quiz_counts(page.evaluate(_QUIZ_ATTEMPTS))
    summary = page.locator(".gradingsummary table tr").evaluate_all("""rows => Object.fromEntries(rows.flatMap(row => {
      const cells = row.querySelectorAll('th,td');
      return cells.length === 2 ? [[cells[0].innerText.trim(), cells[1].innerText.trim()]] : [];
    }))""")
    return assignment_counts(summary)


def read(course, activities, identity, *, on_step):
    ensure_subprocess_capable_loop()
    host = course_host(course)
    results = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(accept_downloads=False, service_workers="block")
            origin = open_course(page, host=host, idc=course.moodle_course_id, identity=identity)
            # `lang=en` below switches the whole Moodle SESSION to English, and sessions are
            # reused across jobs (moodle_direct), so a later gradebook export would come back in
            # English. Remember the professor's language and put it back afterwards.
            language = (page.evaluate("document.documentElement.lang") or "").lower().replace("-", "_")
            page.unroute("**/*")
            page.route("**/*", lambda route: route.continue_() if route.request.method == "GET"
                       and route.request.url.startswith(origin + "/") else route.abort())
            for index, activity in enumerate(activities, 1):
                on_step(f"Checking Moodle grading status for activity {index} of {len(activities)}…")
                try:
                    results[activity.id] = _read_on_page(page, origin, course, activity)
                except (BrowserError, MoodleSourceError, InventoryRefused):
                    results[activity.id] = None
            if language and language != "en" and re.fullmatch(r"[a-z]{2,3}(_[a-z]{2,8})?", language):
                try:
                    open_page(page, origin + f"/my/courses.php?lang={language}", origin=origin)
                except (BrowserError, MoodleSourceError):
                    moodle_direct.forget(host=host)
        finally:
            browser.close()
    return results


def save(engine, course, targets, results):
    with Session(engine) as sess:
        sess.execute(update(Course).where(Course.id == course.id, Course.professor_id == course.professor_id)
                     .values(id=Course.id))
        live_course = sess.get(Course, course.id)
        if not live_course or live_course.professor_id != course.professor_id:
            return {}
        saved = {}
        for activity_id, counts in results.items():
            activity = sess.get(Activity, activity_id)
            if not activity or activity.course_id != course.id or binding(live_course, activity) != targets[activity_id]:
                continue
            row = sess.get(ActivityGradingStatus, activity_id)
            if counts is None:
                if row is not None:
                    sess.delete(row)
                saved[str(activity_id)] = {"state": "unavailable"}
                continue
            host, moodle_course_id, cmid, module = targets[activity_id]
            row = row or ActivityGradingStatus(activity_id=activity_id)
            row.moodle_host, row.moodle_course_id, row.moodle_cmid, row.moodle_modname = host, moodle_course_id, cmid, module
            row.submitted, row.graded = counts
            row.checked_at = datetime.utcnow()
            sess.add(row)
            saved[str(activity_id)] = {"state": _state(*counts), "submitted": counts[0], "graded": counts[1]}
        sess.commit()
        return saved
