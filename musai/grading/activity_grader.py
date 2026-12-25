"""Read one Moodle assignment into a human-reviewable grading inventory.

This is deliberately the read half only.  It does not download student files, call Gemini,
fill a grade, or submit a Moodle form.  The first activity-grader slice needs an authoritative
answer to a smaller question: *who is on this assignment page, who submitted, when, and what
files are attached?*

The grading table is anchored from ``quickgrade_<moodle user id>`` inputs rather than from
``<tr>`` count.  Moodle 3.3 renders extra responsive rows, so the live 33-student table contains
101 body rows; a row-first parser would invent 68 students.  The quick-grade fields are the one
per-student identity the later verified writer will also use.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import PurePosixPath
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.moodle_direct import open_course
from musai.coursebuild.publish import enter_course
from musai.moodle_spaces import PORTAL, course_host


class InventoryRefused(RuntimeError):
    """A page identity or completeness rail failed; nothing was changed."""


_ASSIGNMENT_META_JS = r"""
() => {
  const intro = document.querySelector('#intro, .activity-description');
  const summary = {};
  document.querySelectorAll('table tr').forEach(tr => {
    const cells = Array.from(tr.querySelectorAll('th,td'));
    if (cells.length !== 2) return;
    const key = (cells[0].textContent || '').replace(/\s+/g, ' ').trim();
    const value = (cells[1].textContent || '').replace(/\s+/g, ' ').trim();
    if (key && value) summary[key] = value;
  });
  // Newer Moodle lists the dates above the table instead: "Opened: …", "Due: …".
  document.querySelectorAll('[data-region="activity-dates"] strong').forEach(label => {
    const key = (label.textContent || '').replace(/[\s:]+$/, '').trim();
    const value = (label.parentElement.textContent || '').replace(label.textContent, '').replace(/\s+/g, ' ').trim();
    if (key && value && !(key in summary)) summary[key] = value;
  });
  const lines = intro ? (intro.innerText || '').split(/\n+/).map(s => s.trim()).filter(Boolean) : [];
  return {description: intro ? (intro.innerText || '').trim() : '',
          description_html: intro ? (intro.innerHTML || '').trim() : '',
          intro_title: lines.length ? lines[0] : '', summary: summary,
          page_titles: Array.from(document.querySelectorAll('.breadcrumb li:last-child, #page-header h1, #page-header h2'))
            .map(node => (node.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean)};
}
"""


#: Columns are found by Moodle's column classes (the name and email) or the heading (the submission time,
#: which has no class), and only then by the old positions (c2 name, c3 email, c7 time). Live virtual3 on
#: December 20, 2026 dropped the picture column, so every position moved one place: the "email" read the
#: status, and the submission time read the submission comments.
_GRADING_ROWS_JS = r"""
() => {
  const first = document.querySelector('input[name^="quickgrade_"]');
  const table = first ? first.closest('table') : null;
  const heads = table ? Array.from(table.querySelectorAll('thead th')) : [];
  const position = th => { const m = (th && th.className || '').match(/\bc(\d+)\b/); return m ? m[1] : null; };
  const byClass = name => position(heads.find(th => th.classList.contains(name)));
  const byHeading = pattern => position(heads.find(th => pattern.test((th.textContent || '').replace(/\s+/g, ' ').trim())));
  const nameAt = byClass('fullname') ?? byClass('username') ?? '2';
  const emailAt = byClass('email') ?? '3';
  const timeAt = byClass('timesubmitted')
    ?? byHeading(/^(Última modificación \(entrega\)|Last modified \(submission\))/i) ?? '7';
  return Array.from(document.querySelectorAll('input[name^="quickgrade_"]')).map(grade => {
  const userId = (grade.name || '').replace(/^quickgrade_/, '');
  const tr = grade.closest('tr');
  const cell = n => tr && tr.querySelector('td.cell.c' + n);
  const text = el => el ? (el.textContent || '').replace(/\s+/g, ' ').trim() : '';
  const status = tr && tr.querySelector(
    '.submissionstatussubmitted,.submissionstatusreopened,.submissionstatusdraft,.submissionstatus');
  const comments = document.querySelector('textarea[name="quickgrade_comments_' + userId + '"]');
  const links = tr ? Array.from(tr.querySelectorAll('a[href]')).filter(a => {
    const href = a.getAttribute('href') || '';
    return href.includes('pluginfile.php') && href.includes('submission_files');
  }) : [];
  return {
    moodle_user_id: userId,
    full_name: text(cell(nameAt)),
    email: text(cell(emailAt)),
    status_text: text(status),
    status_class: status ? status.className : '',
    submitted_at: cell(timeAt)?.querySelector('time[datetime]')?.getAttribute('datetime') || text(cell(timeAt)),
    file_names: links.map(a => text(a)).filter(Boolean),
    current_grade: grade.value || '',
    current_comment: comments ? (comments.value || '') : '',
    has_comment_field: !!comments
  };
  });
}
"""


def _fold(value: str) -> str:
    flat = unicodedata.normalize("NFKD", value or "")
    flat = "".join(ch for ch in flat if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", flat).strip().casefold()


def _title_identity(value: str) -> str:
    """Words that identify a title; Moodle punctuation/emoji are presentation, not identity."""
    return re.sub(r"[^\w]+", " ", _fold(value), flags=re.UNICODE).strip()


def _titles_match(live_title: str, stored_title: str) -> bool:
    """Accept an exact title or Moodle's bounded ``Parcial 1`` display suffix."""
    live = _title_identity(live_title)
    stored = _title_identity(stored_title)
    return live == stored or live == f"{stored} parcial 1"


def _summary_value(summary: dict[str, str], *needles: str) -> str:
    wanted = tuple(_fold(n) for n in needles)
    for key, value in summary.items():
        folded = _fold(key)
        if any(n in folded for n in wanted):
            return value
    return ""


def _due(summary: dict[str, str]) -> str:
    """The date labelled exactly "Due" or "Cierre" above a newer Moodle's page."""
    return next((value for key, value in summary.items() if _fold(key) in ("due", "cierre", "vencimiento", "entrega")), "")


def _leading_int(value: str) -> Optional[int]:
    match = re.search(r"\d+", value or "")
    return int(match.group()) if match else None


def parse_assignment_ref(value: str, *, expected_host: str = "") -> int:
    """Accept a Moodle assignment URL or a bare cmid; reject look-alike destinations."""
    raw = (value or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Paste a Moodle assignment link or its numeric activity id.")
    host = parsed.hostname.strip().lower()
    wanted = (expected_host or "").strip().lower()
    if wanted:
        wanted = wanted if "." in wanted else f"{wanted}.uach.mx"
        if host != wanted:
            raise ValueError(f"That link belongs to {host}, but this course is on {wanted}.")
    if parsed.path.rstrip("/") != "/mod/assign/view.php":
        raise ValueError("That is not a Moodle assignment link.")
    cmid = (parse_qs(parsed.query).get("id") or [""])[0]
    if not str(cmid).isdigit() or int(cmid) <= 0:
        raise ValueError("The Moodle assignment link has no numeric id.")
    return int(cmid)


def normalize_status(status_class: str, status_text: str) -> str:
    """Language-tolerant state with unknown as an explicit, safe ending."""
    cls, text = _fold(status_class), _fold(status_text)
    if "submissionstatussubmitted" in cls:
        return "submitted"
    if any(label in text for label in ("sin entrega", "no submission", "not submitted")):
        return "missing"
    return "other"


def shape_rows(raw_rows: list[dict]) -> list[dict]:
    """Validate stable row identities and return the small JSON-safe inventory shape."""
    seen: set[str] = set()
    out: list[dict] = []
    for raw in raw_rows:
        uid = str(raw.get("moodle_user_id") or "").strip()
        if not uid or not uid.isdigit():
            raise InventoryRefused("A quick-grading row had no numeric Moodle user id.")
        if uid in seen:
            raise InventoryRefused(
                f"Moodle rendered quickgrade_{uid} more than once; the roster is ambiguous.")
        seen.add(uid)
        files = [str(name).strip() for name in raw.get("file_names") or [] if str(name).strip()]
        out.append({
            "moodle_user_id": uid,
            "full_name": str(raw.get("full_name") or "").strip(),
            "email": str(raw.get("email") or "").strip(),
            "status": normalize_status(str(raw.get("status_class") or ""),
                                       str(raw.get("status_text") or "")),
            "status_text": str(raw.get("status_text") or "").strip(),
            "submitted_at": str(raw.get("submitted_at") or "").strip(),
            "file_names": files,
            "file_extensions": [PurePosixPath(name).suffix.lower() or "(none)" for name in files],
            "current_grade": str(raw.get("current_grade") or "").strip(),
            "current_comment": str(raw.get("current_comment") or "").strip(),
            "has_comment_field": bool(raw.get("has_comment_field")),
        })
    return out


def _wait(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PWTimeout:
        pass


def _exact_cmid(page, expected: int) -> None:
    got = (parse_qs(urlparse(page.url).query).get("id") or [""])[0]
    if str(got) != str(expected):
        raise InventoryRefused(
            f"Moodle landed on activity id {got or 'unknown'}, expected {expected}. Refusing.")


def _show(page, cmid: int, name: str, value) -> None:
    """Change how this professor sees the grading table, the way a newer Moodle's own page does it: with one more
    word in the address. It is a display preference, never a grade."""
    page.goto(f"https://{urlparse(page.url).hostname}/mod/assign/view.php?id={cmid}&action=grading&{name}={value}",
              wait_until="domcontentloaded", timeout=60000)
    _wait(page)
    _exact_cmid(page, cmid)


def _all_students_on_one_page(page, expected: Optional[int], cmid: int) -> None:
    """Select Moodle's All preference only when completeness requires it.

    This writes a harmless teacher display preference, never a grade.  Before submitting that
    preference form, prove it is not the quick-grading form; old Moodle places both forms on the
    same page and confusing them would be a student-facing write.
    """
    grades = page.locator('input[name^="quickgrade_"]')
    perpage = page.locator('select[name="perpage"]')
    size = perpage.first.input_value() if perpage.count() else ""
    # A full page can hide the rest even when it already has as many rows as Moodle counts students: the
    # professor's own test takes a row too, and is not counted.
    if not (size.isdigit() and grades.count() >= int(size)) and (expected is None or grades.count() >= expected):
        return
    if not perpage.count():
        raise InventoryRefused(
            f"Moodle reports {expected} participants but rendered {grades.count()} grade rows, "
            "and no page-size control exists.")
    options = [perpage.locator("option").nth(i).get_attribute("value")
               for i in range(perpage.locator("option").count())]
    if "-1" not in options:
        raise InventoryRefused("The grading table is paginated and offers no All option.")
    form = perpage.locator("xpath=ancestor::form[1]")
    if not form.locator('[name="submitbutton"]').count():  # found live on Capacitación, December 25, 2026
        _show(page, cmid, "perpage", -1)
        rendered = page.locator('input[name^="quickgrade_"]').count()
        if expected is not None and rendered < expected:
            raise InventoryRefused(
                f"Moodle reports {expected} participants but All rendered {rendered} grade rows.")
        return
    if (form.locator('input[name^="quickgrade_"],textarea[name^="quickgrade_comments_"]')
            .count()):
        raise InventoryRefused(
            "Moodle put the page-size control inside the grade form; refusing to submit it.")
    perpage.select_option("-1")
    form.locator('[name="submitbutton"]').first.click()
    page.wait_for_load_state("domcontentloaded", timeout=60000)
    _wait(page)
    rendered = page.locator('input[name^="quickgrade_"]').count()
    if expected is not None and rendered < expected:
        raise InventoryRefused(
            f"Moodle reports {expected} participants but All rendered "
            f"{rendered} grade rows.")


def read_meta_on_page(page, *, host: str, activity,
                      expected_description_title: Optional[str] = None, check_title: bool = True) -> dict:
    """Open and identify one assignment, returning its text metadata.

    `check_title=False` (who submitted, for a message: task 23 step 7A) keeps the exact-cmid check and skips
    the description-title check, which guards the grader's instructions and refused a live assignment whose
    name adds "(Page 90)" to its description's first line (December 20, 2026)."""
    cmid = int(activity.moodle_cmid)
    page.goto(f"https://{host}/mod/assign/view.php?id={cmid}",
              wait_until="domcontentloaded", timeout=60000)
    _wait(page)
    _exact_cmid(page, cmid)
    meta = page.evaluate(_ASSIGNMENT_META_JS)
    intro_title = str(meta.get("intro_title") or "").strip()
    expected_title = (activity.name if expected_description_title is None
                      else expected_description_title)
    if expected_description_title is not None and not expected_description_title.strip():
        raise InventoryRefused("The reviewed description title must not be blank.")
    # Moodle's own title settles it: homework made in the chat describes itself in its own words, so its
    # description never starts with its name (found live on December 21, 2026). A reviewed description title
    # is still checked against the description.
    named = expected_description_title is None and any(
        _titles_match(title, expected_title) for title in meta.get("page_titles") or [])
    if check_title and not named and intro_title and not _titles_match(intro_title, expected_title):
        raise InventoryRefused(
            f"Activity {cmid} calls itself {intro_title!r}, not {activity.name!r}.")
    summary = meta.get("summary") or {}
    return {
        **meta,
        "participants": _leading_int(_summary_value(
            summary, "participantes", "participants")),
        "deadline": _summary_value(
            summary, "fecha de entrega", "due date", "deadline") or _due(summary),
    }


def read_rows_on_page(page, *, host: str, activity,
                      participants: Optional[int], status_only: bool = False) -> list[dict]:
    """Open, completeness-check and shape the quick-grading rows; never submit the grade form.

    `status_only` (who submitted, for a message: task 23 step 7A) skips the feedback-field check, which only
    the grader's writes need."""
    cmid = int(activity.moodle_cmid)
    page.goto(f"https://{host}/mod/assign/view.php?id={cmid}&action=grading",
              wait_until="domcontentloaded", timeout=60000)
    _wait(page)
    _exact_cmid(page, cmid)
    # The per-student quick-grade fields are what quick grading means. Live virtual3 on December 20, 2026
    # rendered all 39 of them but no `quickgrading` option field, which this check used to require.
    if (not page.locator('input[name^="quickgrade_"]').count()
            and page.locator('input[type="checkbox"][id^="quickgrading"]:not(:checked)').count()):
        _show(page, cmid, "quickgrading", 1)  # off until a professor turns it on once in that Moodle
    if not page.locator('input[name^="quickgrade_"]').count():
        raise InventoryRefused("This assignment has no Moodle quick-grading table.")
    _all_students_on_one_page(page, participants, cmid)
    rows = shape_rows(page.evaluate(_GRADING_ROWS_JS))
    # More rows than students is the professor's own test, sent as a student: Moodle shows it and doesn't count it.
    if participants is not None and len(rows) < participants:
        raise InventoryRefused(
            f"Moodle reports {participants} participants but exposed {len(rows)} "
            "quick-grading rows.")
    if not status_only and any(not row["has_comment_field"] for row in rows):
        raise InventoryRefused(
            "At least one grade row has no matching feedback field; row identity is "
            "not safe enough for the grader.")
    return rows


def open_mapped_course(context, course, identity):
    """`(page, host)`: the course open in a new page, signed in directly to the course's own Moodle.

    The Campus Virtual portal is only the fallback for a course whose Moodle host is not known. The portal
    was down on December 20, 2026 while every direct sign-in worked, so every grading road (the Grades page,
    grading from the chat, scheduled grading, zeros and quizzes) opens the course this way."""
    page = context.new_page()
    expected = course_host(course)
    if expected and expected != PORTAL:
        open_course(page, host=expected, idc=str(course.moodle_course_id), identity=identity)
        return page, expected
    return enter_course(context, page, str(course.moodle_course_id), identity=identity)


def read_assignment(
    *,
    course,
    activity,
    identity,
    headless: bool = True,
    on_step: Optional[Callable[[str], None]] = None,
) -> dict:
    """Return a complete, read-only assignment inventory suitable for a review screen."""
    if not course.moodle_course_id:
        raise InventoryRefused("This course has no Moodle course id.")
    if not activity.moodle_cmid:
        raise InventoryRefused("This activity has no Moodle activity id yet.")
    if activity.course_id != course.id:
        raise InventoryRefused("The activity does not belong to this course.")
    if activity.moodle_modname and activity.moodle_modname != "assign":
        raise InventoryRefused(
            f"{activity.name!r} is a Moodle {activity.moodle_modname}, not an assignment.")

    def step(message: str) -> None:
        if on_step:
            on_step(message)

    ensure_subprocess_capable_loop()
    step("Signing in to Moodle with your stored account…")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        try:
            context = browser.new_context(accept_downloads=False)
            page, host = open_mapped_course(context, course, identity)

            expected_host = (course.moodle_server or "").strip().lower()
            if expected_host:
                expected_host = (expected_host if "." in expected_host
                                 else f"{expected_host}.uach.mx")
                if host != expected_host:
                    raise InventoryRefused(
                        f"Course mapping says {expected_host}, but Moodle opened {host}.")

            cmid = int(activity.moodle_cmid)
            step("Reading the assignment instructions and deadline…")
            meta = read_meta_on_page(page, host=host, activity=activity)
            participants = meta["participants"]
            deadline = meta["deadline"]

            step("Reading every quick-grading row (no files are opened)…")
            rows = read_rows_on_page(
                page, host=host, activity=activity, participants=participants)

            counts = Counter(row["status"] for row in rows)
            extensions = Counter(
                ext for row in rows for ext in row["file_extensions"])
            step(f"Inventory complete: {len(rows)} students, "
                 f"{counts.get('submitted', 0)} submitted.")
            return {
                "ok": True,
                "checked_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "course_id": course.id,
                "activity_id": activity.id,
                "moodle_cmid": cmid,
                "activity_name": activity.name,
                "description": str(meta.get("description") or "").strip(),
                # HTML is intentionally not retained.  It is remote/untrusted markup and the
                # review screen needs text; the vision prompt later receives text too.
                "deadline": deadline,
                "participants": participants if participants is not None else len(rows),
                "status_counts": dict(counts),
                "file_extension_counts": dict(extensions),
                "rows": rows,
            }
        finally:
            browser.close()
