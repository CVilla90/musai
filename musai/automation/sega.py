"""SEGA grade adapter — DRY-RUN read path (LOCAL RUNNER ONLY).

What this does: log into SEGA, open one group, select an evaluación (e.g. PARCIAL 1),
READ the (possibly locked) grade table, and diff it against the 0–10 grades MUSAI
computed. It prints the same kind of per-student summary the original uploader does.

RAILS (structural, not a flag):
  • This module contains NO code that clicks *Guardar* (save) or *Confirmar* (confirm).
    It is physically incapable of writing to SEGA. The save path is deliberately not
    implemented here yet; when it is added it must require dry_run=False + an explicit
    human action AND click only the evaluación-specific 'Guardar Cambios' — never
    'Confirmar'. (PLAN §0 rail 1; CLAUDE.md.)
  • Read-only, so it is safe even though UACH has closed the grading window — selecting
    an evaluación just shows its (locked) grades, which we read.

Adapted from the mature ``sega_grade_uploader/upload_grades.py`` (login, group-list nav,
open-group polling, native/bootstrap select, table snapshot), trimmed to the read path.

CLI:
    python -m musai.automation.sega --group 1-LED-A --partial "Parcial 1"
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, Page, TimeoutError as PWTimeout

from musai import paths
from musai.config import settings
from musai.automation._log import logger as log
from musai.automation._loop import ensure_subprocess_capable_loop
from musai.mapping import sega_group_of
from musai.sega_periods import evaluation_label, normalized
from musai.audit import current_actor

SHOT_DIR = paths.SCREENSHOTS

# Materia label as it appears in the SEGA group list (no accents, upper).
MATERIA_BY_LEVEL = {1: "INGLES I", 2: "INGLES II", 3: "INGLES III", 4: "INGLES IV"}


def sega_subject(course) -> str:
    """The subject as SEGA lists it: an English course by its level, any other by its own name."""
    if re.match(r"(?:INGL|ENGL)", (course.subject or "").strip().upper()):
        return MATERIA_BY_LEVEL.get(course.level, course.subject)
    return course.subject
# A grade token: 10, 10.0, or N.N (one decimal). Matrículas (6–10 digits) and faltas
# (plain ints) never match N.N, so this safely picks a grade out of locked row text.
_GRADE_RX = re.compile(r"\b(10(?:\.0)?|[0-9]\.[0-9])\b")


# ── browser helpers (ported, read-only) ───────────────────────────────────────
def _shot(page: Page, name: str) -> None:
    try:
        SHOT_DIR.mkdir(parents=True, exist_ok=True)
        path = SHOT_DIR / f"{name}_{datetime.now():%Y%m%d_%H%M%S}.png"
        page.screenshot(path=str(path), full_page=True)
        log.info(f"Screenshot → {path}")
    except Exception:
        pass


_CONFIRMS = re.compile(r"confirm", re.I)
_WRITES = re.compile(r"confirm|guardar", re.I)
_CLOSES = re.compile(r"^\s*(cerrar|close|×)\s*$", re.I)
_ACKNOWLEDGES = re.compile(r"^\s*(cerrar|close|×|ok|aceptar|entendido)\s*$", re.I)


def sega_context(browser, *, saving: bool = False):
    """A SEGA browser context that can't send Confirmar, whatever is clicked: that request never leaves the
    computer. Unless `saving`, Guardar's can't either, so a read-only check stays read-only."""
    context = browser.new_context()

    def guard(route):
        request = route.request
        sends = request.method != "GET" or request.resource_type in ("xhr", "fetch")
        if sends and (_CONFIRMS if saving else _WRITES).search(urlsplit(request.url).path):
            log.error("SEGA was about to receive a request MUS+AI never sends. It was stopped.")
            return route.abort()
        return route.continue_()

    context.route("**/*", guard)
    return context


def _close_popup(page: Page) -> None:
    """Close a notice by a button that can only close it: one named Cerrar, or a pop-up's only button.

    A pop-up that asks something ("Confirmar PARCIAL 1" / "Ahora no") is left alone. Before December 22, 2026 the
    first button of any pop-up was clicked, whatever it said.
    """
    try:
        close = page.get_by_role("button", name=_CLOSES).first
        if close.count():
            close.click(timeout=800)
    except Exception:
        pass
    try:
        dialogs = page.locator("[role='dialog']:visible, .swal2-popup:visible")
        for index in range(dialogs.count()):
            buttons = dialogs.nth(index).locator("button:visible")
            if buttons.count() == 1 and _ACKNOWLEDGES.match(buttons.first.inner_text(timeout=800) or ""):
                buttons.first.click(timeout=800)
    except Exception:
        pass


def _login(page: Page, base_url: str, user: str, pwd: str, *, capture_failure: bool = True) -> None:
    log.step("Logging in to SEGA…")
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    _close_popup(page)

    def on_home() -> bool:
        try:
            if page.get_by_text(re.compile(r"Calificaciones?\s*y\s*faltas|Calificaciones por grupo", re.I)).count():
                return True
            return "sign_in" not in (page.url or "")
        except Exception:
            return False

    if on_home():
        log.success("Already authenticated.")
        return

    form = page.locator("form").first
    for loc in (
        page.get_by_label("Usuario UACH:", exact=False),
        page.get_by_placeholder(re.compile(r"usuario", re.I)),
        form.locator("input[name*='user' i]"),
        page.locator("input[type='text']"),
    ):
        try:
            if loc.count():
                loc.first.fill(user, timeout=5000); break
        except Exception:
            continue
    for loc in (
        page.get_by_label("Contraseña:", exact=False),
        page.get_by_placeholder(re.compile(r"contraseña|password", re.I)),
        form.locator("input[type='password']"),
    ):
        try:
            if loc.count():
                loc.first.fill(pwd, timeout=5000); break
        except Exception:
            continue
    clicked = False
    for loc in (
        page.get_by_role("button", name=re.compile(r"Entrar|Ingresar|Login", re.I)),
        form.locator("button[type='submit']"),
        form.locator("input[type='submit']"),
    ):
        try:
            if loc.count():
                loc.first.click(timeout=5000); clicked = True; break
        except Exception:
            continue
    if not clicked:
        page.keyboard.press("Enter")
    try:
        page.wait_for_load_state("networkidle", timeout=60000)
    except PWTimeout:
        pass
    _close_popup(page)
    if "sign_in" in (page.url or "") and not on_home():
        if capture_failure:
            _shot(page, "sega_login_failed")
        raise RuntimeError("SEGA login failed." + (" Screenshot saved." if capture_failure else ""))
    log.success("Logged in to SEGA.")


def _origin(url: str) -> str:
    m = re.match(r"(https?://[^/]+)", url or "")
    return m.group(1) if m else ""


def _go_to_group_list(page: Page, base_url: str, timeout: int = 20000) -> None:
    log.step("Opening the group list…")
    target = _origin(page.url) or _origin(base_url)
    page.goto(target + "/calificaciones/maestro", wait_until="domcontentloaded", timeout=timeout)
    try:
        page.wait_for_selector("#Loader", state="hidden", timeout=timeout)
    except PWTimeout:
        pass
    _close_popup(page)


def _near_label(page: Page, label_text: str):
    lab = page.locator(f"label:has-text('{label_text}')").first
    if lab.count():
        parent = lab.locator("xpath=ancestor::*[self::div or self::section][1]")
        return parent if parent.count() else lab
    return page.locator(f"xpath=//*[contains(normalize-space(.), '{label_text}')]").first


def _open_group(page: Page, materia: str, grupo: str, timeout: float = 10.0) -> bool:
    """Open the one row with this exact group AND subject, accents aside. Never the group with another subject."""
    wanted_grupo, wanted_materia = normalized(grupo or ""), normalized(materia or "")
    if not wanted_grupo:  # an empty pattern would match every row
        log.error("No group to open in SEGA: write the course's group on its Overview page.")
        return False
    grupo_rx = re.compile(rf"(?<!\w){re.escape(wanted_grupo)}(?!\w)")
    log.step(f"Opening group {grupo} ({materia})…")

    def read_rows():
        try:
            return [normalized(text) for text in page.evaluate(
                "() => Array.from(document.querySelectorAll('table tr')).map(tr => tr.innerText || '')")]
        except Exception:
            return []

    deadline = time.time() + timeout
    rows = read_rows()
    while time.time() < deadline and not any(grupo_rx.search(t) for t in rows):
        page.wait_for_timeout(200)
        rows = read_rows()

    materia_rx = re.compile(rf"(?<!\w){re.escape(wanted_materia)}(?!\w)")
    matches = [i for i, text in enumerate(rows) if grupo_rx.search(text) and materia_rx.search(text)]
    if not wanted_materia or len(matches) != 1:
        _shot(page, "sega_group_not_found")
        return False

    try:
        page.locator("table tr").nth(matches[0]).click(timeout=5000)
    except Exception:
        return False

    # Grade-entry page is ready when the Evaluación picker (a <select>) is present.
    deadline = time.time() + 10
    while time.time() < deadline:
        cont = _near_label(page, "Evaluación")
        if cont.count() and cont.locator("select").count():
            _close_popup(page)
            return True
        page.wait_for_timeout(200)
    return False


def _select_evaluacion(page: Page, evaluacion: str) -> bool:
    log.step(f"Selecting evaluación · {evaluacion}…")
    container = _near_label(page, "Evaluación")
    if not container.count():
        return False
    sel = container.locator("select").first
    if not sel.count():
        return False
    try:
        sel.locator("option").first.wait_for(state="attached", timeout=6000)
    except Exception:
        pass
    wanted = evaluation_label(evaluacion)
    if not wanted:
        return False
    opts = sel.locator("option")
    for i in range(opts.count()):
        t = (opts.nth(i).inner_text() or "").strip()
        if evaluation_label(t) == wanted:
            sel.select_option(value=opts.nth(i).get_attribute("value") or t)
            # Let the (locked) table for this evaluación render.
            try:
                page.wait_for_selector("#Loader", state="hidden", timeout=8000)
            except PWTimeout:
                pass
            page.wait_for_timeout(800)
            return True
    return False


def _snapshot(page: Page) -> dict[str, dict]:
    """matrícula → {grade, source, row_text}. Reads a <select> when present (open
    grading) and falls back to a grade token in the row text (locked grading)."""
    try:
        rows = page.evaluate(r"""
            () => Array.from(document.querySelectorAll('table tr')).map(tr => {
                const text = (tr.innerText || '').replace(/\s+/g, ' ').trim();
                const m = text.match(/\b(\d{6,10})\b/);
                const sel = tr.querySelector('select');
                let sv = '';
                if (sel) {
                    sv = (sel.value || '').trim();
                    if (sel.selectedIndex >= 0 && sel.options[sel.selectedIndex]) {
                        const t = (sel.options[sel.selectedIndex].textContent || '').trim();
                        if (t) sv = t;
                    }
                }
                return { matricula: m ? m[1] : '', has_select: !!sel, sel_value: sv, row_text: text };
            }).filter(r => r.matricula);
        """)
    except Exception:
        return {}

    out: dict[str, dict] = {}
    for r in rows:
        grade, src = None, "none"
        if r["has_select"]:
            g = _GRADE_RX.search(r["sel_value"] or "")
            if g:
                grade, src = float(g.group(1)), "select"
            else:
                # An open grade dropdown's row text contains *all* of its option labels,
                # including 10. Parsing that text turns an untouched placeholder into a
                # fictitious perfect grade. A present select is authoritative: no selected
                # grade means the cell is blank.
                src = "select_blank"
        else:
            # Locked view: strip the matrícula, then take the first grade-looking token.
            tail = re.sub(r"\b\d{6,10}\b", "", r["row_text"])
            g = _GRADE_RX.search(tail)
            if g:
                grade, src = float(g.group(1)), "text"
        out[r["matricula"]] = {"grade": grade, "source": src, "row_text": r["row_text"]}
    return out


def _evaluation_date(page: Page) -> str | None:
    """The selected evaluación's date as SEGA shows it: "DD/MM/YYYY", "" when blank, None when unreadable.

    Read-only: the same single visible input the save-only writer sets (`sega_writer._set_date`).
    SEGA fills that input with "-" when the evaluación has no date (its page code, December 20, 2026).
    """
    try:
        control = page.locator('input[name="month"]:visible')
        if control.count() != 1:
            return None
        value = re.sub(r"\s+", "", control.input_value() or "")
    except Exception:
        return None
    if not value or value == "-":  # SEGA's page shows "-" for an evaluación with no date yet
        return ""
    try:
        datetime.strptime(value, "%d/%m/%Y")
    except ValueError:
        return None
    return value


_CLOSED_JS = r"""() => {
    const shown = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
    const boxes = Array.from(document.querySelectorAll('input[name="month"]'));
    if (!boxes.length || boxes.some(shown)) return null;
    const first = selector => Array.from(document.querySelectorAll(selector)).filter(shown)
        .map(e => (e.innerText || '').replace(/\s+/g, ' ').trim())
        .find(text => text && !/^espere un momento/i.test(text)) || '';
    return first('.note-info-yw h4') || first('.swal2-title') || '';
}"""


def _capture_closed(page: Page) -> str | None:
    """None while the selected evaluación takes grades; once it doesn't, SEGA's own notice ("" if none shows).

    SEGA hides its date box under the same condition that hides its save and confirm buttons
    (`parcial_confirmado || cierre_captura || valida_fechas` in its page code), and shows the reason
    under the table and in a pop-up: "Ya se ha realizado el cierre de ordinarios" for the partials
    and the final, "Ya se realizo el cierre extraordinario" for the special exams, or "Ya terminaron
    las fechas de captura de calificaciones para este grupo." A date box that is there but hidden
    means closed. Read-only.
    """
    try:
        return page.evaluate(_CLOSED_JS)
    except Exception:
        return None


def simulated() -> bool:
    """True when SEGA_BASE_URL points at this machine (the local simulator), for honest audit records."""
    host = re.sub(r"^https?://", "", settings.sega_base_url or "").split("/", 1)[0].rsplit(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "[::1]")


# ── public entry ──────────────────────────────────────────────────────────────
def dry_run_plan(sess, course, partial) -> dict:
    """What a dry run compares: the uploading value of every enrolled student's saved partial grade."""
    from sqlmodel import select
    from musai.grading import freshness
    from musai.models import PartialGrade, Student, Enrollment

    names = {s.matricula: s.full_name for s in sess.exec(
        select(Student).join(Enrollment, Enrollment.student_id == Student.id)
        .where(Enrollment.course_id == course.id)).all()}
    computed: dict[str, float] = {}
    outdated = freshness.outdated(sess, partial)
    for pg in sess.exec(select(PartialGrade).where(PartialGrade.partial_id == partial.id).join(
            Enrollment, Enrollment.student_id == PartialGrade.student_id).where(
                Enrollment.course_id == course.id)).all():
        if pg.student_id in outdated:
            raise RuntimeError("Recompute grades with the current marks, weights and activities before reviewing SEGA.")
        st = sess.get(Student, pg.student_id)
        if st:
            computed[st.matricula] = pg.sega_value  # curved/overridden value that uploads
    return {"names": names, "computed": computed, "evaluacion": partial.sega_evaluacion,
            "materia": sega_subject(course),
            "sega_group": sega_group_of(course),
            "group_code": course.group_code, "partial_id": partial.id, "env": course.moodle_env}


# A special period (Extraordinario, Título de Suficiencia) from the chat (December 21, 2026): its grades are the
# registered students' exam grades, as the Grades page's SEGA preview shows them, never the whole enrolled roster.
SPECIAL_REGISTRATIONS = "Check who is registered for {period} on the Special Exams page first."
SPECIAL_MAPPING = "Assign {period}'s exam to it in the Activities tab first."
SPECIAL_EMPTY = "Nobody is registered for {period}."
SPECIAL_MISSING = "{count} registered students have no grade in {period} yet:"
SPECIAL_MISSING_ONE = "1 registered student has no grade in {period} yet:"
SPECIAL_WORDS = (SPECIAL_REGISTRATIONS, SPECIAL_MAPPING, SPECIAL_EMPTY, SPECIAL_MISSING, SPECIAL_MISSING_ONE)


class SpecialNotReady(RuntimeError):
    """Why a special period can't go to SEGA yet: a message template, its params, and who has no grade."""

    def __init__(self, template: str, params: dict, missing: list[str] | None = None):
        super().__init__(template)
        self.template, self.params, self.missing = template, params, missing or []


def special_plan(sess, course, partial) -> dict:
    """What goes to SEGA for a special period: every registered student's exam grade (0-10), or SpecialNotReady.

    The roster is the latest checked SEGA registration list matched to this course; a student registered
    without a grade stops the whole period (SEGA must get the complete list, as for the scheduled save).
    """
    from sqlmodel import select
    from musai.grading import sega_preview
    from musai.models import Activity

    activities = list(sess.exec(select(Activity).where(Activity.course_id == course.id)))
    preview = sega_preview.periods(sess, course, [partial], activities)[0]
    if preview["state"] == "registrations":
        raise SpecialNotReady(SPECIAL_REGISTRATIONS, {"period": partial.name})
    if preview["state"] != "captured":
        raise SpecialNotReady(SPECIAL_MAPPING, {"period": partial.name})
    students = preview["students"]
    if not students:
        raise SpecialNotReady(SPECIAL_EMPTY, {"period": partial.name})
    missing = [student["name"] for student in students if student["grade"] is None]
    if missing:
        raise SpecialNotReady(SPECIAL_MISSING_ONE if len(missing) == 1 else SPECIAL_MISSING,
                              {"period": partial.name, "count": len(missing)}, missing)
    return {"names": {student["matricula"]: student["name"] for student in students},
            "computed": {student["matricula"]: float(student["grade"]) for student in students},
            "evaluacion": partial.sega_evaluacion, "materia": sega_subject(course),
            "sega_group": sega_group_of(course),
            "group_code": course.group_code, "partial_id": partial.id, "env": course.moodle_env,
            "special": True, "exam_date": preview.get("date")}


def period_plan(sess, course, partial) -> dict:
    """`special_plan` for a special period, else `dry_run_plan`."""
    from musai.sega_periods import is_special_period

    return special_plan(sess, course, partial) if is_special_period(partial.sega_evaluacion) else \
        dry_run_plan(sess, course, partial)


def _read_sega(plan: dict, user: str, pwd: str, *, headless: bool, with_state: bool = False):
    """One read-only SEGA session: open the exact group and evaluación, snapshot the grade table.

    With `with_state`, returns `(snapshot, {"date", "closed"})`: the date as `_evaluation_date` reads
    it, and `_capture_closed`: None while the evaluación takes grades, else SEGA's notice.
    """
    base_url = settings.sega_base_url
    ensure_subprocess_capable_loop()  # see musai/automation/_loop.py
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        page = sega_context(browser).new_page()
        try:
            _login(page, base_url, user, pwd)
            _go_to_group_list(page, base_url)
            if not _open_group(page, plan["materia"], plan["sega_group"]):
                raise RuntimeError(f"Could not open group {plan['sega_group']} in SEGA. Screenshot saved.")
            if not _select_evaluacion(page, plan["evaluacion"]):
                _shot(page, "sega_eval_not_found")
                raise RuntimeError(f"Could not select evaluación '{plan['evaluacion']}'. Screenshot saved.")
            _shot(page, f"sega_{plan['group_code']}_{plan['evaluacion'].replace(' ', '_')}")
            snapshot = _snapshot(page)
            closed = _capture_closed(page)
            if closed is not None:
                log.warning(f"SEGA is closed for {plan['evaluacion']}. {closed}".strip())
            return (snapshot, {"date": _evaluation_date(page), "closed": closed}) if with_state else snapshot
        finally:
            page.context.close()
            browser.close()


def dry_run_upload(group_code: str, partial_name: str, *, headless: bool = False) -> dict:
    """Read-only SEGA dry-run: diff SEGA's current values vs MUSAI's computed grades."""
    from sqlmodel import Session, select
    from musai.db import init_db, engine
    from musai.models import Partial

    from musai.semesters import course_for

    init_db()
    with Session(engine) as sess:
        # Active semester — uploading last semester's grades would be the worst kind of bug.
        course = course_for(sess, group_code)
        if course is None:
            raise RuntimeError(f"No course '{group_code}' in the current semester.")
        partial = sess.exec(
            select(Partial).where(Partial.course_id == course.id, Partial.name == partial_name)
        ).first()
        if partial is None:
            raise RuntimeError(f"No partial '{partial_name}' for course '{group_code}'.")
        plan = dry_run_plan(sess, course, partial)
        course_id = course.id

    if not plan["computed"]:
        raise RuntimeError(
            f"No computed PartialGrades for {group_code} / {partial_name}. "
            f"Map activities and recompute first."
        )

    user, pwd = settings.sega_username, settings.sega_password
    if not user or not pwd:
        raise RuntimeError("SEGA credentials missing (set UACH_/SEGA_ creds in MUSAI/.env).")

    log.header(f"SEGA DRY-RUN · {group_code} · {plan['evaluacion']}  (read-only, no writes)")
    if plan["sega_group"] != group_code:
        log.info(f"SEGA group label: {plan['sega_group']}")
    sega = _read_sega(plan, user, pwd, headless=headless)
    diff = _print_diff(group_code, plan["evaluacion"], plan["computed"], plan["names"], sega)
    _record_dry_run(plan["partial_id"], group_code, plan["evaluacion"], plan["env"], plan["computed"], sega, diff,
                    recheck=(course_id, plan))
    return diff


CHANGED = "The grades changed since the review. Ask again in the chat."
TARGET_CHANGED = "This period's SEGA group or evaluation changed since the review. Ask again in the chat."


def _same_plan(plan: dict, other: dict) -> bool:
    return (plan["computed"] == other["computed"] and plan["sega_group"] == other["sega_group"]
            and evaluation_label(plan["evaluacion"]) == evaluation_label(other["evaluacion"]))


def dry_run_for_course(course_id: int, partial_id: int, *, user: str, password: str,
                       expected: dict[str, float] | None = None, group: str | None = None,
                       evaluation: str | None = None, headless: bool = True) -> dict:
    """The same read-only dry run for one course and period, with the professor's own SEGA login.

    Used by the Course Assistant (task 23 step 5B). Returns counts only, never names or rows, plus
    the evaluación's current SEGA `date` ("" blank, None unreadable) and `closed`: None while the
    evaluación takes grades, else SEGA's notice ("" when it shows none). `expected`, `group` and
    `evaluation` are what the professor reviewed: a different plan or target is refused before
    SEGA opens, and the plan is checked again, under the course lock, before anything is recorded.
    """
    from sqlmodel import Session
    from musai.db import engine
    from musai.models import Course, Partial
    from musai.semesters import active_semester

    with Session(engine) as sess:
        course, partial = sess.get(Course, course_id), sess.get(Partial, partial_id)
        if course is None or partial is None or partial.course_id != course.id:
            raise RuntimeError("This grading period is not part of the course.")
        semester = active_semester(sess)
        if semester is None or course.semester_id != semester.id:
            raise RuntimeError("SEGA only takes grades for a course in the active semester.")
        try:
            plan = period_plan(sess, course, partial)
        except SpecialNotReady:  # the review found it ready: something changed since
            raise RuntimeError(CHANGED) from None
    if not plan["computed"]:
        raise RuntimeError("Recompute the period before checking SEGA.")
    if (group is not None and plan["sega_group"] != group) or (
            evaluation is not None and evaluation_label(plan["evaluacion"]) != evaluation):
        raise RuntimeError(TARGET_CHANGED)
    if expected is not None and plan["computed"] != expected:
        raise RuntimeError(CHANGED)
    if not user or not password:
        raise RuntimeError("Save your SEGA login in Settings and try again.")
    log.header(f"SEGA DRY-RUN · {plan['group_code']} · {plan['evaluacion']}  (read-only, no writes)")
    sega, state = _read_sega(plan, user, password, headless=headless, with_state=True)
    diff = diff_summary(plan["computed"], sega)
    _record_dry_run(plan["partial_id"], plan["group_code"], plan["evaluacion"], plan["env"], plan["computed"],
                    sega, diff, recheck=(course_id, plan))
    return diff | {"complete": _complete_roster_diff(diff), "date": state["date"], "closed": state["closed"]}


def _record_dry_run(partial_id, group_code, evaluacion, env, computed, sega, diff, *, recheck=None):
    """Record the existing checked/skipped classification and audit, never grade values.

    `recheck=(course_id, plan)`: under the course lock, the period's plan must still be the one SEGA
    was compared with, or nothing is recorded (a grade changed while SEGA was being read).
    """
    from sqlmodel import Session, select, update
    from musai.db import engine
    from musai.models import Course, Partial, PartialGrade, Student
    from musai.audit import log as audit_log
    with Session(engine) as sess:
        if recheck is not None:
            course_id, plan = recheck
            sess.execute(update(Course).where(Course.id == course_id).values(id=Course.id))
            course, partial = sess.get(Course, course_id), sess.get(Partial, partial_id)
            try:
                now = period_plan(sess, course, partial) if course and partial else None
            except RuntimeError:
                now = None
            if now is None or not _same_plan(plan, now):
                raise RuntimeError(CHANGED)
        checked = 0
        skipped = 0
        if _complete_roster_diff(diff):
            deactivated = set(computed) - set(sega)
            rows = sess.exec(select(PartialGrade).where(
                PartialGrade.partial_id == partial_id)).all()
            for row in rows:
                student = sess.get(Student, row.student_id)
                if student is None:
                    continue
                # A later read-only comparison must not erase evidence that a human save
                # workflow recorded separately.
                if row.sega_status != "saved":
                    if student.matricula in deactivated:
                        row.sega_status = "skipped_deactivated"
                        skipped += 1
                    else:
                        row.sega_status = "dry_run_ok"
                        checked += 1
                    sess.add(row)
        audit_log(sess, "sega_dryrun_live", actor=current_actor(),
                  target=f"group:{group_code} eval:{evaluacion}", env=env, dry_run=True,
                  detail={k: diff[k] for k in ("matches", "differs", "missing_in_sega",
                                               "extra_in_sega", "blank", "unreadable")} |
                         {"dashboard_rows_checked": checked,
                          "dashboard_rows_skipped_deactivated": skipped} |
                         ({"simulator": True} if simulated() else {}))
        sess.commit()


def _complete_roster_diff(diff: dict) -> bool:
    """True when every active SEGA row is safe and Moodle-only rows are classifiable.

    A student present in the current Moodle roster but absent from SEGA is treated as
    deactivated and skipped.  The reverse mismatch and unreadable controls remain hard
    failures.  At least one active row must be present so an empty/failed table cannot be
    mistaken for a fully deactivated group.
    """
    classified = (int(diff.get("matches") or 0) + int(diff.get("differs") or 0) +
                  int(diff.get("blank") or 0) + int(diff.get("unreadable") or 0) +
                  int(diff.get("missing_in_sega") or 0))
    active = (int(diff.get("matches") or 0) + int(diff.get("differs") or 0) +
              int(diff.get("blank") or 0) + int(diff.get("unreadable") or 0))
    return bool(
        int(diff.get("total") or 0) > 0 and
        active > 0 and
        classified == int(diff.get("total") or 0) and
        int(diff.get("extra_in_sega") or 0) == 0 and
        int(diff.get("unreadable") or 0) == 0
    )


def diff_summary(computed: dict[str, float], sega: dict[str, dict]) -> dict:
    """Describe one snapshot without emitting names, rows or model prompts."""
    counts = dict(matches=0, differs=0, missing_in_sega=0, extra_in_sega=0,
                  blank=0, unreadable=0)
    for matricula, expected in computed.items():
        row = sega.get(matricula)
        if row is None:
            counts['missing_in_sega'] += 1
        elif row['grade'] is None:
            counts['blank' if row.get('source') == 'select_blank' else 'unreadable'] += 1
        elif abs(float(row['grade']) - float(expected)) <= 0.05:
            counts['matches'] += 1
        else:
            counts['differs'] += 1
    counts['extra_in_sega'] = len(set(sega) - set(computed))
    return counts | {'skipped_deactivated': counts['missing_in_sega'],
                     'active_total': len(computed) - counts['missing_in_sega'],
                     'total': len(computed)}


def _print_diff(group_code, evaluacion, computed, names, sega) -> dict:
    log.header(f"DIFF · {group_code} · {evaluacion}")
    print(f"  {'matrícula':<9} {'student':<26} {'SEGA now':>9} {'MUSAI':>7}  status")
    print(f"  {'-'*9} {'-'*26} {'-'*9} {'-'*7}  {'-'*22}")
    matches = differs = missing = blank = unreadable = 0
    for mat in sorted(computed, key=lambda m: names.get(m, m)):
        musai_v = computed[mat]
        row = sega.get(mat)
        nm = (names.get(mat, mat) or mat)[:26]
        if row is None:
            missing += 1
            print(f"  {mat:<9} {nm:<26} {'—':>9} {musai_v:>7.1f}  ○ deactivated · skip")
            continue
        sv = row["grade"]
        if sv is None:
            if row.get("source") == "select_blank":
                blank += 1
                print(f"  {mat:<9} {nm:<26} {'(blank)':>9} {musai_v:>7.1f}  · ready to enter")
            else:
                unreadable += 1
                print(f"  {mat:<9} {nm:<26} {'(locked)':>9} {musai_v:>7.1f}  · couldn't read value")
        elif abs(sv - musai_v) <= 0.05:
            matches += 1
            print(f"  {mat:<9} {nm:<26} {sv:>9.1f} {musai_v:>7.1f}  ✓ match")
        else:
            differs += 1
            print(f"  {mat:<9} {nm:<26} {sv:>9.1f} {musai_v:>7.1f}  Δ {sv - musai_v:+.1f}")
    extra = sorted(set(sega) - set(computed))
    for mat in extra:
        print(f"  {mat:<9} {'(in SEGA, not in MUSAI)':<26} {str(sega[mat]['grade']):>9} {'—':>7}  ⚠ extra")
    total = len(computed)
    active_total = total - missing
    log.info(f"{total} MUSAI grades · ✓ {matches} match · Δ {differs} differ · "
             f"{blank} blank · ○ {missing} deactivated/skipped · {unreadable} unreadable · "
             f"{len(extra)} extra in SEGA")
    log.warning("DRY-RUN — nothing was written to SEGA.")
    return diff_summary(computed, sega)


def main() -> None:
    ap = argparse.ArgumentParser(description="SEGA dry-run (read-only): diff vs MUSAI grades.")
    ap.add_argument("--group", required=True, help="group_code, e.g. 1-LED-A")
    ap.add_argument("--partial", default="Parcial 1", help="partial name, e.g. 'Parcial 1'")
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()
    try:
        dry_run_upload(args.group, args.partial, headless=args.headless)
    except Exception as e:
        log.error(f"SEGA dry-run failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
