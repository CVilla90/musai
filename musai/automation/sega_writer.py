"""Save-only SEGA grade writer.

This module is deliberately separate from the read-only adapter.  It requires an exact
operation token, accepts only a complete active-SEGA matrícula match, refuses changed values,
selects each grade by its visible numeric label, and clicks one uniquely named
evaluación-specific save button at most once.  Moodle-only students explicitly classified as
deactivated by the latest dry-run are retained locally and excluded from the SEGA write.  A fresh
read decides whether that single attempt succeeded.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from contextlib import contextmanager
from datetime import datetime

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright
from sqlmodel import Session, select

from musai.audit import log as audit_log
from musai.automation._log import logger as log
from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.sega import (
    sega_subject,
    _capture_closed,
    _close_popup,
    _evaluation_date,
    _go_to_group_list,
    _login,
    _open_group,
    _select_evaluacion,
    _shot,
    _snapshot,
    diff_summary,
    simulated,
)
from musai.config import settings
from musai.db import engine, init_db
from musai.mapping import sega_group_of
from musai.sega_periods import PERIODS, evaluation_label
from musai import switches
from musai.models import Activity, Course, Enrollment, Partial, PartialGrade, Student
from musai.grading import weights
from musai.semesters import active_semester, course_for
from musai.audit import current_actor


class SaveRefused(RuntimeError):
    """Raised before a remote save when an identity or freshness rail does not hold."""


class SavePaused(SaveRefused):
    """The owner stopped SEGA saves in every app (`musai/switches.py`)."""

    MESSAGE = "Saving grades in SEGA is paused for everyone right now. Nothing was saved."


def _partition_computed(computed: dict[str, float], statuses: dict[str, str]) -> tuple[dict, list[str]]:
    """Split the complete Moodle plan into active SEGA rows and deactivated skips."""
    allowed = {"dry_run_ok", "saved", "skipped_deactivated"}
    if set(statuses) != set(computed) or any(
            status not in allowed for status in statuses.values()):
        raise SaveRefused(
            "Every current partial grade must pass a live SEGA dry-run before saving.")
    skipped = sorted(
        matricula for matricula, status in statuses.items()
        if status == "skipped_deactivated"
    )
    active = {
        matricula: grade for matricula, grade in computed.items()
        if matricula not in set(skipped)
    }
    if not active:
        raise SaveRefused("The live SEGA group has no active students to save.")
    return active, skipped


def _load_operation(group_code: str, partial_name: str, *, require_date=True) -> dict:
    """Load the complete current roster. This alone never authorizes a save."""
    init_db()
    with Session(engine) as sess:
        course = course_for(sess, group_code)
        if course is None:
            raise SaveRefused(f"No course '{group_code}' in the current semester.")
        partial = sess.exec(select(Partial).where(
            Partial.course_id == course.id,
            Partial.name == partial_name,
        )).first()
        if partial is None:
            raise SaveRefused(f"No partial '{partial_name}' for course '{group_code}'.")
        operation = _operation_for(sess, course, partial)
        sega_date = (partial.sega_date or "").strip()
        if not operation["sega_group"] or not operation["evaluacion"] or (require_date and not sega_date):
            raise SaveRefused("The course has no complete SEGA group/evaluación/date mapping.")
        try:
            if sega_date:
                datetime.strptime(sega_date, "%d/%m/%Y")
        except ValueError:
            raise SaveRefused("The SEGA date must use DD/MM/YYYY.")
        return operation | {"sega_date": sega_date}


def _operation_for(sess, course, partial) -> dict:
    """The complete current roster of one period, without its date. This alone never authorizes a save."""
    students = sess.exec(select(Student).join(
        Enrollment, Enrollment.student_id == Student.id,
    ).where(Enrollment.course_id == course.id)).all()
    if len({student.matricula for student in students}) != len(students):
        raise SaveRefused("The current roster contains duplicate matrículas.")
    names = {student.matricula: student.full_name for student in students}

    rows = sess.exec(select(PartialGrade).where(
        PartialGrade.partial_id == partial.id).join(
            Enrollment, Enrollment.student_id == PartialGrade.student_id).where(
                Enrollment.course_id == course.id)).all()
    binding = weights.current_binding(sess, partial)
    if any(not weights.matches_computation(row, binding) for row in rows):
        raise SaveRefused("Recompute grades with the current weights and activity mappings before saving.")
    computed: dict[str, float] = {}
    statuses: dict[str, str] = {}
    for row in rows:
        student = sess.get(Student, row.student_id)
        if student:
            if student.matricula in computed:
                raise SaveRefused('The current roster has duplicate partial grades.')
            computed[student.matricula] = row.sega_value
            statuses[student.matricula] = row.sega_status

    if set(computed) != set(names):
        raise SaveRefused(
            "The computed grade set is not the complete current Moodle roster.")
    live_group = sega_group_of(course)
    stored_label = (partial.sega_evaluacion or "").strip().upper()
    canonical = evaluation_label(stored_label)
    evaluacion = canonical if canonical in PERIODS else stored_label
    return {
        "course_id": course.id,
        "professor_id": course.professor_id,
        "semester_id": course.semester_id,
        "partial_id": partial.id,
        "group_code": course.group_code,
        "sega_group": live_group,
        "materia": sega_subject(course),
        "evaluacion": evaluacion,
        "sega_date": "",
        "env": course.moodle_env,
        "computed": computed,
        "statuses": statuses,
        "names": names,
    }


def _operation(group_code: str, partial_name: str) -> dict:
    """Saving still requires the complete plan to pass the live dry-run rail."""
    operation = _load_operation(group_code, partial_name)
    active, skipped = _partition_computed(operation['computed'], operation['statuses'])
    return operation | {'computed': active, 'skipped_deactivated': skipped}


@contextmanager
def _browser_scope(headless, session):
    if session is not None:
        yield session
        return
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        context = browser.new_context()
        try:
            yield browser, context, context.new_page()
        finally:
            try:
                context.close()
            finally:
                browser.close()


def _grade_controls(page) -> list[dict]:
    """Read each matrícula's current dropdown and its allowed visible labels."""
    rows = page.evaluate(r"""
        () => Array.from(document.querySelectorAll('table tr')).map((tr, rowIndex) => {
            const text = (tr.innerText || '').replace(/\s+/g, ' ').trim();
            const m = text.match(/\b(\d{6,10})\b/);
            const select = tr.querySelector('select');
            if (!m || !select) return null;
            let selectedText = '';
            if (select.selectedIndex >= 0 && select.options[select.selectedIndex]) {
                selectedText = (select.options[select.selectedIndex].textContent || '').trim();
            }
            return {
                matricula: m[1], row_index: rowIndex, disabled: !!select.disabled,
                selected_text: selectedText,
                option_labels: Array.from(select.options).map(
                    option => (option.textContent || '').trim())
            };
        }).filter(Boolean)
    """)
    return list(rows or [])


def _as_grade(value: str) -> float | None:
    match = re.fullmatch(r"(?:10(?:\.0)?|[0-9]\.[0-9])", (value or "").strip())
    return float(match.group(0)) if match else None


def _preflight(computed: dict[str, float], controls: list[dict]) -> list[dict]:
    """Refuse anything except a complete roster of blank or already-matching controls."""
    live: dict[str, dict] = {}
    for control in controls:
        matricula = str(control.get("matricula") or "")
        if not matricula or matricula in live:
            raise SaveRefused("SEGA contains a missing or duplicate matrícula row.")
        live[matricula] = control
    if set(live) != set(computed):
        missing = sorted(set(computed) - set(live))
        extra = sorted(set(live) - set(computed))
        raise SaveRefused(
            f"SEGA roster differs from MUSAI (missing={len(missing)}, extra={len(extra)}).")

    fill: list[dict] = []
    for matricula, expected in computed.items():
        control = live[matricula]
        if control.get("disabled"):
            raise SaveRefused(f"The grade control for {matricula} is disabled.")
        label = f"{float(expected):.1f}"
        if label not in set(control.get("option_labels") or []):
            raise SaveRefused(f"SEGA does not offer grade {label} for {matricula}.")
        selected_text = str(control.get("selected_text") or "").strip()
        current = _as_grade(selected_text)
        if current is None and selected_text and not selected_text.casefold().startswith(
                "seleccionar una opci"):
            raise SaveRefused(
                f"SEGA already contains a non-numeric value for {matricula}.")
        if current is not None and abs(current - float(expected)) > 0.05:
            raise SaveRefused(
                f"SEGA already contains a different grade for {matricula}.")
        if current is None:
            fill.append({
                "matricula": matricula,
                "row_index": int(control["row_index"]),
                "label": label,
            })
    return fill


def _fill_controls(page, fill: list[dict]) -> None:
    """Select the planned visible grade labels; this does not submit the form."""
    rows = page.locator("table tr")
    for item in fill:
        matricula_rx = re.compile(
            rf"(?<!\d){re.escape(item['matricula'])}(?!\d)")
        matching_rows = rows.filter(has_text=matricula_rx)
        if matching_rows.count() != 1:
            raise SaveRefused(
                f"The row for {item['matricula']} is no longer unique.")
        # Angular may reindex rows after selections. Resolve the live row by matrícula for
        # every value instead of trusting the numeric position captured by the preflight.
        grade = matching_rows.first.locator(
            'select[name="calificacion"]:visible:has(option[label="10.0"])')
        if grade.count() != 1 or grade.is_disabled():
            raise SaveRefused(
                f"The grade control for {item['matricula']} changed before selection.")
        grade.select_option(label=item["label"])
        selected = grade.locator("option:checked")
        if selected.count() != 1 or (selected.inner_text() or "").strip() != item["label"]:
            raise SaveRefused(f"SEGA did not retain the selection for {item['matricula']}.")


def _preflight_increases(computed: dict[str, float], controls: list[dict],
                         expected_existing: dict[str, float]) -> list[dict]:
    """Explicit recovery path: exact fresh baseline, complete roster, numeric increases only."""
    if set(expected_existing) != set(computed):
        raise SaveRefused("Recovery baseline must cover every active student.")
    if len(controls) != len(computed) or {c['matricula'] for c in controls} != set(computed):
        raise SaveRefused("Recovery SEGA roster changed.")
    fill = []
    for control in controls:
        mat = control['matricula']
        current = _as_grade(str(control.get('selected_text') or ''))
        expected, target = float(expected_existing[mat]), float(computed[mat])
        if (current is None or not all(math.isfinite(v) and 0.1 <= v <= 10
                                       for v in (expected, target))):
            raise SaveRefused("Recovery requires finite numeric existing grades.")
        if abs(current - expected) > 1e-9:
            raise SaveRefused("SEGA grade changed after recovery review.")
        if target < current - 1e-9:
            raise SaveRefused("Recovery must never lower an existing SEGA grade.")
        label = f'{target:.1f}'
        if abs(float(label) - target) > 1e-9:
            raise SaveRefused("Recovery target must use one decimal place.")
        if control.get('disabled') or label not in set(control.get('option_labels') or []):
            raise SaveRefused("Recovery grade control is disabled or target unavailable.")
        if target > current + 1e-9:
            fill.append({'matricula': mat, 'row_index': int(control['row_index']), 'label': label})
    return fill


def _read_date(page) -> str:
    control = page.locator('input[name="month"]:visible')
    if control.count() != 1 or control.is_disabled():
        raise SaveRefused("The existing evaluation date cannot be read uniquely.")
    value = re.sub(r'\s+', '', control.input_value() or '')
    try:
        datetime.strptime(value, '%d/%m/%Y')
    except ValueError:
        raise SaveRefused("The existing evaluation date is unreadable.")
    return value


def _read_date_or_blank(page) -> str:
    """The evaluation date, or "" when SEGA has none yet. Unreadable is a refusal."""
    value = _evaluation_date(page)
    if value is None:
        raise SaveRefused("The existing evaluation date cannot be read uniquely.")
    return value


def _set_date(page, value: str) -> None:
    """Set and verify the one visible SEGA evaluation-date input."""
    control = page.locator('input[name="month"]:visible')
    if control.count() != 1 or control.is_disabled():
        raise SaveRefused("The unique SEGA evaluation-date input is unavailable.")
    control.fill(value)
    control.press("Enter")
    control.press("Tab")
    try:
        page.keyboard.press("Escape")
        control.evaluate("el => el.blur()")
    except Exception:
        pass
    page.wait_for_timeout(200)
    normalized = re.sub(r"\s+", "", control.input_value() or "")
    if normalized != value:
        raise SaveRefused(
            f"SEGA did not retain the evaluation date {value}.")


def _save_control(page, evaluacion: str):
    """Return only the one exact evaluación-specific save button."""
    label = f"Guardar Cambios de {evaluacion}"
    control = page.get_by_role("button", name=label, exact=True)
    if control.count() != 1 or control.is_disabled():
        raise SaveRefused(f"The unique '{label}' button is unavailable.")
    return control


def _verify(computed: dict[str, float], live: dict[str, dict]) -> dict:
    missing = sorted(set(computed) - set(live))
    extra = sorted(set(live) - set(computed))
    unreadable = []
    differs = []
    matches = []
    for matricula, expected in computed.items():
        row = live.get(matricula)
        if row is None:
            continue
        grade = row.get("grade")
        if grade is None:
            unreadable.append(matricula)
        elif abs(float(grade) - float(expected)) <= 0.05:
            matches.append(matricula)
        else:
            differs.append(matricula)
    return {
        "matches": len(matches),
        "differs": len(differs),
        "missing": len(missing),
        "extra": len(extra),
        "unreadable": len(unreadable),
        "total": len(computed),
        "complete": (len(matches) == len(computed) and not missing and not extra and
                     not differs and not unreadable),
    }


def save_grades(group_code: str, partial_name: str, *, authorization: str,
                headless: bool = True, session=None, expected_operation=None,
                replacement_baseline: dict[str, float] | None = None,
                preserve_date: bool = False) -> dict:
    """Perform one explicitly authorized save and verify every value from a fresh read."""
    operation = _operation(group_code, partial_name)
    if expected_operation is not None:
        keys = ('course_id', 'partial_id', 'professor_id', 'semester_id', 'sega_group',
                'evaluacion', 'sega_date', 'materia')
        expected_active = {mat: value for mat, value in expected_operation['computed'].items()
                           if mat not in operation['skipped_deactivated']}
        if (any(operation[key] != expected_operation[key] for key in keys) or
                operation['computed'] != expected_active):
            raise SaveRefused('The local plan changed after the batch was prepared.')
    verb = 'SAVE INCREASES' if replacement_baseline is not None else 'SAVE'
    expected_authorization = f"{verb} {operation['sega_group']} {operation['evaluacion']}"
    if replacement_baseline is not None and not preserve_date:
        raise SaveRefused('Recovery replacement must preserve the existing evaluation date.')
    if authorization.strip().upper() != expected_authorization:
        raise SaveRefused(
            f"Exact authorization required: {expected_authorization}")

    user, password = settings.sega_username, settings.sega_password
    if not user or not password:
        raise SaveRefused("SEGA credentials are missing.")

    return _save_operation(operation, user, password, actor=current_actor(), headless=headless, session=session,
                           replacement_baseline=replacement_baseline, preserve_date=preserve_date)


def scheduled_operation(sess, course, partial_id, deadline, *, registered=None):
    """Load only the authorized course and period using the scheduled original deadline."""
    from musai.grading import sega_preview
    from musai.sega_periods import is_special_period

    partial = sess.get(Partial, partial_id)
    if partial is None or partial.course_id != course.id:
        raise SaveRefused("The scheduled SEGA period changed.")
    semester = active_semester(sess)
    if semester is None or course.semester_id != semester.id:
        raise SaveRefused("Automatic SEGA uploads require an evaluation in the active semester.")
    evaluation = evaluation_label(partial.sega_evaluacion)
    group = sega_group_of(course)
    if not group or evaluation not in PERIODS:
        raise SaveRefused("The course has no exact SEGA group and evaluation.")
    activities = list(sess.exec(select(Activity).where(Activity.course_id == course.id)))
    receipt = sega_preview.periods(sess, course, [partial], activities)[0]
    students = receipt["students"]
    computed = {student["matricula"]: student["grade"] for student in students}
    if is_special_period(evaluation):
        expected = set(registered or ())
    else:
        expected = set(sess.exec(select(Student.matricula).join(Enrollment).where(Enrollment.course_id == course.id)))
    if (not expected or len(computed) != len(students) or set(computed) != expected
            or any(value is None or not math.isfinite(value) or not 0 <= value <= 10 for value in computed.values())):
        raise SaveRefused("The scheduled SEGA evaluation needs a complete verified roster of Gradebook marks.")
    return {"course_id": course.id, "partial_id": partial.id, "professor_id": course.professor_id,
            "semester_id": course.semester_id, "group_code": course.group_code, "sega_group": group,
            "materia": sega_subject(course), "evaluacion": evaluation,
            "sega_date": deadline.strftime("%d/%m/%Y"), "env": course.moodle_env,
            "computed": computed, "skipped_deactivated": []}


def save_scheduled(operation, *, identity, actor, replacement_baseline=None, before_save=None):
    """Save a fully scoped scheduled evaluation using the professor's stored SEGA account."""
    if not identity.username or not identity.password:
        raise SaveRefused("SEGA credentials are missing.")
    return _save_operation(operation, identity.username, identity.password, actor=actor, headless=True, session=None,
                           replacement_baseline=replacement_baseline, preserve_date=replacement_baseline is not None,
                           scheduled=True, before_save=before_save, keep_existing_date=True)


def chat_operation(sess, course, partial_id, *, date: str) -> dict:
    """The Course Assistant's save (task 23 step 5B-2): one course and period by id, with the date its card showed.

    Still needs every current grade to have passed the live dry run (`_partition_computed`).
    """
    partial = sess.get(Partial, partial_id)
    if partial is None or partial.course_id != course.id:
        raise SaveRefused("The SEGA period changed.")
    semester = active_semester(sess)
    if semester is None or course.semester_id != semester.id:
        raise SaveRefused("SEGA only takes grades for a course in the active semester.")
    from musai.sega_periods import is_special_period

    special = is_special_period(partial.sega_evaluacion)
    operation = _special_operation(sess, course, partial) if special else _operation_for(sess, course, partial)
    if not operation["sega_group"] or operation["evaluacion"] not in PERIODS:
        raise SaveRefused("The course has no exact SEGA group and evaluation.")
    try:
        datetime.strptime(date, "%d/%m/%Y")
    except (TypeError, ValueError):
        raise SaveRefused("The SEGA date must use DD/MM/YYYY.")
    if special:  # every registered student: the chat's check refused any of them missing from SEGA
        active, skipped = dict(operation["computed"]), []
    else:
        active, skipped = _partition_computed(operation["computed"], operation["statuses"])
    return operation | {"sega_date": date, "planned": operation["computed"], "computed": active,
                        "skipped_deactivated": skipped, "origin": "chat"}


def _special_operation(sess, course, partial) -> dict:
    """A special period's registered students and their exam grades, in `_operation_for`'s shape."""
    from musai.automation import sega

    try:
        plan = sega.special_plan(sess, course, partial)
    except sega.SpecialNotReady:
        raise SaveRefused("The special exam's registrations or grades changed.") from None
    return {"course_id": course.id, "professor_id": course.professor_id, "semester_id": course.semester_id,
            "partial_id": partial.id, "group_code": course.group_code, "sega_group": plan["sega_group"],
            "materia": plan["materia"], "evaluacion": evaluation_label(partial.sega_evaluacion), "sega_date": "",
            "env": course.moodle_env, "computed": plan["computed"], "statuses": {}, "names": plan["names"]}


def save_from_chat(operation, *, identity, actor, keep_date: bool, current_date: str, before_save=None) -> dict:
    """Save one period from the chat with the professor's own SEGA login: the save button once, nothing final.

    `current_date` is SEGA's evaluation date as the check read it ("" for none). With `keep_date`
    SEGA's date stays as it is; otherwise the operation's date is written. Either way SEGA's date
    must still be `current_date` when the save starts, and a fresh read verifies grades and date.
    """
    if operation.get("origin") != "chat":
        raise SaveRefused("Not a chat operation.")
    if not identity.username or not identity.password:
        raise SaveRefused("SEGA credentials are missing.")
    if keep_date and operation["sega_date"] != current_date:
        raise SaveRefused("The live evaluation date differs from the reviewed local date.")
    return _save_operation(operation, identity.username, identity.password, actor=actor, headless=True,
                           session=None, replacement_baseline=None, preserve_date=keep_date,
                           write_date=not keep_date, expected_date=None if keep_date else current_date,
                           strict=True, before_save=before_save)


def _save_operation(operation, user, password, *, actor, headless, session, replacement_baseline,
                    preserve_date, scheduled=False, before_save=None, write_date=False, expected_date=None,
                    strict=False, keep_existing_date=False):
    """`write_date`: the operation's date must end up in SEGA (scheduled saves always). `expected_date`:
    SEGA's date before the save ("" for none); anything else is refused before staging.
    `keep_existing_date` (scheduled saves, the owner, December 20, 2026): when SEGA already has a date, it
    stays, whatever the operation's date; the operation's date is written only when SEGA has none."""
    if not switches.on(switches.SEGA):
        raise SavePaused(SavePaused.MESSAGE)
    write_date = write_date or scheduled

    def open_exact_group(page):
        args = (page, operation["materia"], operation["sega_group"])
        return _open_group(*args, strict=True) if scheduled or strict else _open_group(*args)

    def login(page):
        if scheduled:
            _login(page, settings.sega_base_url, user, password, capture_failure=False)
        else:
            _login(page, settings.sega_base_url, user, password)

    log.header(
        f"SEGA SAVE · {operation['sega_group']} · {operation['evaluacion']} · one attempt")
    ensure_subprocess_capable_loop()
    save_attempted = False
    save_timed_out = False
    save_response_status = None
    verification_error = ""
    verification = {"complete": False, "total": len(operation["computed"])}
    verification_diff = None
    original_date = operation["sega_date"]  # the date SEGA ends with: SEGA's own when it is kept
    evidence_name = re.sub(r'[^a-zA-Z0-9_-]+', '_',
                           f"{operation['sega_group']}_{operation['evaluacion']}")

    with _browser_scope(headless, session) as (browser, context, page):
        verify_context = None
        try:
            if session is None:
                login(page)
            _go_to_group_list(page, settings.sega_base_url)
            if not open_exact_group(page):
                raise SaveRefused("The exact SEGA group could not be opened.")
            if not _select_evaluacion(page, operation["evaluacion"]):
                raise SaveRefused("The exact SEGA evaluación could not be selected.")
            closed = _capture_closed(page)
            if closed is not None:
                raise SaveRefused(f"SEGA is closed for this evaluación. {closed}".strip())

            controls = _grade_controls(page)
            fill = (_preflight(operation["computed"], controls) if replacement_baseline is None
                    else _preflight_increases(operation['computed'], controls, replacement_baseline))
            if keep_existing_date and not preserve_date and _read_date_or_blank(page):
                preserve_date = True
            original_date = _read_date(page) if preserve_date else operation['sega_date']
            if preserve_date and original_date != operation['sega_date'] and not keep_existing_date:
                raise SaveRefused('The live evaluation date differs from the reviewed local date.')
            if expected_date is not None and _read_date_or_blank(page) != expected_date:
                raise SaveRefused("SEGA's evaluation date changed since the check.")
            date_update = False
            if write_date and not preserve_date:
                try:
                    date_update = _read_date(page) != operation["sega_date"]
                except SaveRefused:
                    date_update = True
            if fill or date_update:
                if not preserve_date:
                    log.step(f"Setting evaluation date · {operation['sega_date']}…")
                    _set_date(page, operation["sega_date"])
                log.step(f"Selecting {len(fill)} matrícula-bound grades…")
                _fill_controls(page, fill)
                staged = _verify(operation["computed"], _snapshot(page))
                if not staged["complete"]:
                    raise SaveRefused("The staged values do not exactly match the MUSAI plan.")
                if preserve_date and _read_date(page) != original_date:
                    raise SaveRefused('The existing evaluation date changed while staging grades.')
                if before_save:
                    before_save()
                save = _save_control(page, operation["evaluacion"])
                if not scheduled:
                    _shot(page, f"sega_before_save_{evidence_name}")
                log.step("Clicking the exact evaluación save button once…")
                save_attempted = True
                try:
                    with page.expect_response(
                        lambda response: (
                            "/guardar_calificaciones.json" in response.url and
                            response.request.method == "POST"
                        ),
                        timeout=30000,
                    ) as response_info:
                        save.click(timeout=10000)
                    save_response_status = response_info.value.status
                except PWTimeout:
                    save_timed_out = True
                try:
                    page.wait_for_selector("#Loader", state="hidden", timeout=20000)
                except PWTimeout:
                    pass
                try:
                    page.wait_for_load_state("networkidle", timeout=15000)
                except PWTimeout:
                    pass
            else:
                log.info("Every SEGA value already matches; no save click is needed.")

            log.step("Opening a new browser session for fresh verification…")
            try:
                verify_context = browser.new_context()
                verify_page = verify_context.new_page()
                login(verify_page)
                _go_to_group_list(verify_page, settings.sega_base_url)
                if not open_exact_group(verify_page):
                    raise RuntimeError("group did not reopen")
                if not _select_evaluacion(verify_page, operation["evaluacion"]):
                    raise RuntimeError("evaluación did not reopen")
                live = _snapshot(verify_page)
                verification = _verify(operation["computed"], live)
                if preserve_date:
                    verification['date_preserved'] = _read_date(verify_page) == original_date
                    verification['complete'] = verification['complete'] and verification['date_preserved']
                if write_date and not preserve_date:
                    verification["date_matches"] = _read_date(verify_page) == operation["sega_date"]
                    verification["complete"] = verification["complete"] and verification["date_matches"]
                verification_diff = diff_summary(operation["computed"], live)
                if not scheduled:
                    _shot(verify_page, f"sega_after_save_{evidence_name}")
            except Exception as exc:
                if not save_attempted:
                    raise
                verification_error = str(exc)
                # Matching grades prove nothing about the date: a read that fails part-way verifies nothing.
                verification["complete"] = False
                if preserve_date:
                    verification.setdefault("date_preserved", False)
                if write_date and not preserve_date:
                    verification.setdefault("date_matches", False)
        except Exception as exc:
            if not save_attempted:
                raise
            verification_error = verification_error or str(exc)
        finally:
            if verify_context is not None:
                verify_context.close()

    outcome = "saved" if verification.get("complete") else "unknown"
    result = {
        "ok": True,
        "mode": "sega_save",
        "date": original_date,
        "date_matches": verification.get("date_matches"),
        "outcome": outcome,
        "group": operation["sega_group"],
        "evaluacion": operation["evaluacion"],
        "save_attempted": save_attempted,
        "save_timed_out": save_timed_out,
        "save_response_status": save_response_status,
        "skipped_deactivated": len(operation["skipped_deactivated"]),
        "verification": verification,
        "verification_diff": verification_diff,
        "verification_error": verification_error,
        "increases_only": replacement_baseline is not None,
        "date_preserved": verification.get('date_preserved'),
    }

    with Session(engine) as sess:
        rows = sess.exec(select(PartialGrade).where(
            PartialGrade.partial_id == operation["partial_id"])).all()
        if outcome == "saved":
            now = datetime.utcnow()
            for row in rows:
                student = sess.get(Student, row.student_id)
                exact = scheduled or operation.get("origin") == "chat"
                if (student and student.matricula in operation["computed"]
                        and (not exact or abs(row.sega_value - operation["computed"][student.matricula]) < 1e-9)):
                    row.sega_status = "saved"
                    row.uploaded_at = row.uploaded_at or now
                    sess.add(row)
        audit_log(
            sess,
            "sega_save_verified" if outcome == "saved" else "sega_save_unknown",
            actor=actor,
            target=(f"group:{operation['group_code']} "
                    f"eval:{operation['evaluacion']}"),
            env=operation["env"],
            dry_run=False,
            detail={
                "course_id": operation.get("course_id"),
                "save_attempted": save_attempted,
                "save_timed_out": save_timed_out,
                "save_response_status": save_response_status,
                "skipped_deactivated": len(operation["skipped_deactivated"]),
                "increases_only": replacement_baseline is not None,
                "date_preserved": verification.get('date_preserved'),
                **({"origin": operation["origin"], "date": operation["sega_date"]} if operation.get("origin") else {}),
                **({"simulator": True} if simulated() else {}),
                "replacements": ({mat: {'before': old, 'after': operation['computed'][mat]}
                                  for mat, old in replacement_baseline.items()
                                  if operation['computed'][mat] > old}
                                 if replacement_baseline is not None else {}),
                **verification,
                "verification_error": verification_error,
            },
        )
        sess.commit()

    if outcome == "saved":
        log.success(
            f"Verified {verification['matches']}/{verification['total']} saved grades; "
            f"skipped {len(operation['skipped_deactivated'])} deactivated student(s).")
    else:
        log.warning("Save result is unknown. Nothing was retried; inspect SEGA manually.")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Explicit SEGA save-only grade writer.")
    parser.add_argument("--group", required=True)
    parser.add_argument("--partial", required=True)
    parser.add_argument("--authorization", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        log.error("Refused: --apply is required for the save-only writer.")
        raise SystemExit(2)
    try:
        save_grades(
            args.group,
            args.partial,
            authorization=args.authorization,
            headless=args.headless,
        )
    except Exception as exc:
        log.error(f"SEGA save refused: {exc}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
