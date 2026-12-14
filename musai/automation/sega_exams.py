"""Read a professor's SEGA schedule and confirmed special-exam registrations."""

import re
from contextlib import contextmanager
from datetime import datetime, time

from playwright.sync_api import Error as BrowserError, sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.sega import _login
from musai.config import settings
from musai.sega_periods import SPECIAL_PERIODS, evaluation_label

ORIGIN = "https://sega.uach.mx"
SCHEDULE = ORIGIN + "/horario_de_evaluaciones/maestro"
_LOGIN = ORIGIN + "/usuarios/sign_in"
_KEY = re.compile(r"openModal\(\s*(\d{1,12})\s*,\s*(\d{1,6})\s*\)")
_HOURS = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?)\s*(?:Hrs?\.?)?\s*[-–]\s*"
                    r"(\d{1,2}:\d{2}(?::\d{2})?)\s*(?:Hrs?\.?)?", re.I)
_TABLE = """() => {
  const tables = [...document.querySelectorAll('table')].filter(table =>
    [...table.querySelectorAll('thead th')].map(cell => cell.textContent.trim()).join('|') ===
    'Facultad|Materia|Descripción|Grupo|Tipode Grupo|Evaluación|Fecha|Hora|Lugar|Acciones');
  if (tables.length !== 1 || !tables[0].tBodies.length) return null;
  return [...tables[0].tBodies].flatMap(body => [...body.rows]).map(row => ({
    cells: [...row.cells].map(cell => cell.innerText.trim()),
    key: row.querySelector('[ng-click*="openModal"]')?.getAttribute('ng-click') || '',
  }));
}"""


class ExamReadError(RuntimeError):
    """A safe, user-facing schedule or registration error."""


def _schedule(rows, *, start, end):
    if not isinstance(rows, list):
        raise ExamReadError("SEGA did not return the evaluation schedule.")
    exams = {}
    try:
        for row in rows:
            cells = row["cells"]
            if len(cells) == 1 and re.search(r"sin (registros|resultados)|no hay", cells[0], re.I):
                continue
            faculty, subject_code, subject, group, _, period, when, hours, location, _ = cells
            period = evaluation_label(period)
            if period not in SPECIAL_PERIODS:
                continue
            day = datetime.strptime(when, "%d/%m/%Y").date()
            if not start <= day <= end:
                continue
            group_id, evaluation_id = _KEY.fullmatch(row["key"]).groups()
            begins, ends = (_clock(value) for value in _HOURS.fullmatch(hours).groups())
            key = f"{group_id}:{evaluation_id}"
            if not all((subject, group, faculty)) or key in exams:
                raise ValueError
            exams[key] = {"key": key, "group_id": group_id, "period": period, "faculty": faculty,
                          "subject_code": subject_code, "subject": subject, "group": group,
                          "date": day.isoformat(), "starts": begins, "ends": ends, "location": location}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ExamReadError("SEGA returned an evaluation row that could not be verified.") from None
    return sorted(exams.values(), key=lambda item: (item["date"], item["starts"], item["group"], item["period"]))


def _clock(value):
    parts = [int(field) for field in value.split(":")]
    return time(*parts).isoformat(timespec="minutes")


def _registrations(payload):
    if not isinstance(payload, list):
        raise ExamReadError("SEGA returned an unreadable registration list.")
    students = {}
    try:
        for row in payload:
            number = str(row["Matricula"]).strip()
            name = " ".join(row["Alumno"].split())
            if not re.fullmatch(r"[0-9]{5,12}", number) or not name or number in students:
                raise ValueError
            students[number] = {"matricula": number, "name": name}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ExamReadError("SEGA returned an unreadable registration list.") from None
    return sorted(students.values(), key=lambda student: (student["name"], student["matricula"]))


def _allowed(request):
    return (request.url.startswith(ORIGIN + "/") and
            (request.method in ("GET", "HEAD") or (request.method == "POST" and request.url == _LOGIN)))


@contextmanager
def checked_session(username, password):
    """Open the authenticated professor page in an isolated, read-only browser."""
    if settings.sega_base_url != _LOGIN:
        raise ExamReadError("Set the verified SEGA sign-in address before refreshing.")
    ensure_subprocess_capable_loop()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(service_workers="block")
            context.route("**/*", lambda route: route.continue_() if _allowed(route.request) else route.abort())
            page = context.new_page()
            _login(page, _LOGIN, username, password, capture_failure=False)
            response = page.goto(SCHEDULE, wait_until="load", timeout=25000)
            if not response or not response.ok or page.url.rstrip("/") != SCHEDULE:
                raise ExamReadError("SEGA did not open the professor’s evaluation schedule.")
            page.wait_for_function("() => Boolean(document.querySelector('.table-light.table-auto-layout'))",
                                   timeout=12000)
            yield page
        finally:
            browser.close()


def check_sign_in(username, password):
    with checked_session(username, password):
        pass


def read_exams(identity, *, start, end, on_step):
    """Authenticate once, read the schedule and fetch each listed roster with a GET."""
    if settings.sega_base_url != _LOGIN:
        raise ExamReadError("Set the verified SEGA sign-in address before refreshing.")
    ensure_subprocess_capable_loop()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(service_workers="block")
                context.route("**/*", lambda route: route.continue_() if _allowed(route.request) else route.abort())
                page = context.new_page()
                on_step("Signing in to SEGA…")
                _login(page, _LOGIN, identity.username, identity.password, capture_failure=False)
                on_step("Reading the evaluation schedule…")
                response = page.goto(SCHEDULE, wait_until="load", timeout=25000)
                if not response or not response.ok or page.url.rstrip("/") != SCHEDULE:
                    raise ExamReadError("SEGA did not open the professor’s evaluation schedule.")
                page.wait_for_function("() => Boolean(document.querySelector('.table-light.table-auto-layout'))",
                                       timeout=12000)
                exams = _schedule(page.evaluate(_TABLE), start=start, end=end)
                for index, exam in enumerate(exams, start=1):
                    on_step(f"Checking registration list {index} of {len(exams)}…")
                    group_id, evaluation_id = exam["key"].split(":")
                    try:
                        roster = page.request.get(
                            f"{ORIGIN}/get_alumnos_horario_evaluaciones/{group_id}/{evaluation_id}.json",
                            timeout=12000, max_redirects=0,
                        )
                        if not roster.ok:
                            raise ExamReadError("SEGA did not confirm one registration list.")
                        exam["students"] = _registrations(roster.json())
                    except (BrowserError, ExamReadError, ValueError):
                        exam["students"] = None
                return exams
            finally:
                browser.close()
    except ExamReadError:
        raise
    except (BrowserError, RuntimeError):
        raise ExamReadError("SEGA could not finish checking the schedule. Try refreshing again.") from None
