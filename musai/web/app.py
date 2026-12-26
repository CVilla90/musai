import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from time import monotonic
from unicodedata import normalize
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from markupsafe import Markup
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from musai import access, i18n, jobs, metering, my_courses, observability, paths, use_counts, workspace_tabs
from musai.config import settings
from musai.db import init_db, engine
from musai.models import CourseFaculty, ProfessorCockpitFilters, Semester
from musai.moodle_spaces import (CAPACITACION, PORTAL, capacitacion_access, course_host,
                                 source_host, source_preferences)
from musai.professors import courses_owned_by, semester_ids_with_courses
from musai.version import LABEL as VERSION_LABEL
from musai.semesters import campus_time, ensure_current_semester, resolve_semester, semester_label, semester_window

from musai.web import auth as auth_mod
from musai.web import language as lang_mod
from musai.web import pwa
from musai.web.navigation import course_choices, shown_tabs
from musai.web.deps import current_professor
from musai.web.format import grade_pill_style, grade_colors, long_day, month_year, recovery_deadline, short_moment
from musai.web import charts
from musai.web.markdown import render_markdown

TEMPLATES_DIR = Path(__file__).parent / "templates"
FOUNDER_PORTRAIT = Path(__file__).parent / "assets" / "founder-portrait.jpg"
BRAND_NAME = "MUS+AI"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["brand_name"] = BRAND_NAME
templates.env.globals["ui_asset"] = pwa.ui_asset
templates.env.globals["course_choices"] = course_choices
templates.env.globals["shown_tabs"] = shown_tabs
templates.env.globals["tab_hues"] = workspace_tabs.HUES
templates.env.globals["grade_pill_style"] = grade_pill_style
templates.env.globals["grade_colors"] = grade_colors
# Every template can ask who is signed in without each route passing it down.
templates.env.globals["current_user"] = auth_mod.current_user
templates.env.globals["is_panel_owner"] = auth_mod.is_panel_owner
templates.env.filters["assistant_markdown"] = render_markdown
templates.env.filters["chart"] = charts.draw
templates.env.filters["recovery_deadline"] = recovery_deadline
templates.env.filters["campus_time"] = campus_time


def _gap_count(text) -> int:
    """How many numbered gaps a drag-and-drop question's text has ([[1]], [[2]]…)."""
    from musai.coursebuild.content_agent import GAP

    return len(GAP.findall(str(text or "")))


templates.env.filters["gap_count"] = _gap_count
templates.env.globals["moodle_course_host"] = course_host


@pass_context
def _period_name(context, name: str) -> str:
    return semester_label(name, lang_mod.current(context["request"]))


templates.env.globals["period_name"] = _period_name


@pass_context
def _short_moment(context, value):
    request = context.get("request")
    return short_moment(value, lang_mod.current(request) if request is not None else i18n.DEFAULT)


templates.env.filters["short_moment"] = _short_moment
COCKPIT_FILTERS = ("space", "subject", "level", "faculty")


@pass_context
def t(ctx, text: str, **params) -> Markup:
    """`{{ t("Cockpit") }}` — this string, in this request's language.

    A Jinja global rather than something each route passes down, for the same reason
    `current_user` is one: forty routes remembering to include a translator is forty chances to
    forget, and the ones that forgot would render English inside an otherwise Spanish page —
    which reads as a broken translation rather than as a missing wire.

    `@pass_context` is what makes the call site short. The language depends on the request, the
    request is already in every template context, so the template does not have to say so.

    ⚠️ Returns `Markup`, because a fair number of these sentences carry a `<strong>` around the
    load-bearing half. That is safe only as long as the catalogue is ours: interpolated values
    go through `escape()` inside `i18n.translate`, and nothing user-supplied is ever a key.
    """
    request = ctx.get("request")
    lang = lang_mod.current(request) if request is not None else i18n.DEFAULT
    return Markup(i18n.translate(text, lang, **params))


@pass_context
def msg(ctx, text) -> Markup:
    """`{{ msg(result.error) }}`: a job's error or step, in this request's language, escaped.

    Unlike `t()`, the text is data: a Moodle page or an exception can put `<` in it. An exact
    catalogue match is translated; anything else renders as written. Either way it is escaped.
    """
    from markupsafe import escape

    if not text:
        return Markup("")
    request = ctx.get("request")
    language = lang_mod.current(request) if request is not None else i18n.DEFAULT
    return escape(i18n.translate(str(text), language))


@pass_context
def lang(ctx) -> str:
    """The BCP-47 code for `<html lang="…">`.

    🔴 Not a constant, which is what it used to be: `base.html` declared `lang="es"` and served
    English while `landing.html` declared `lang="en"`, so the two disagreed with each other and
    both disagreed with the page. That is not cosmetic — it is what makes a screen reader
    pronounce English prose with Spanish phonetics, and what makes a browser offer to translate
    a page that is already in the reader's language.
    """
    request = ctx.get("request")
    return lang_mod.current(request) if request is not None else i18n.DEFAULT


@pass_context
def day_name(ctx, day) -> str:
    """`{{ day_name(when) }}`: "Friday, January 12", or "viernes 12 de enero"."""
    request = ctx.get("request")
    return long_day(day, lang_mod.current(request) if request is not None else i18n.DEFAULT)


@pass_context
def moment(ctx, value) -> str:
    """`{{ moment(action.closes) }}`: "Friday, January 15, 18:00", or "viernes 15 de enero, 18:00"."""
    when = datetime.fromisoformat(str(value))
    return f"{day_name(ctx, when)}, {when:%H:%M}"


@pass_context
def month_name(ctx, value) -> str:
    """`{{ month_name("2025-08-11") }}`: "August 2025", or "agosto de 2025"."""
    request = ctx.get("request")
    return month_year(datetime.fromisoformat(str(value)), lang_mod.current(request) if request is not None else i18n.DEFAULT)


templates.env.globals["day_name"] = day_name
templates.env.globals["month_name"] = month_name
templates.env.globals["source_host"] = source_host
templates.env.globals["moment"] = moment
templates.env.globals["t"] = t
templates.env.globals["msg"] = msg
templates.env.filters["without_class"] = i18n.without_class
templates.env.globals["lang"] = lang
templates.env.globals["LANGUAGES"] = i18n.LANGUAGES
templates.env.globals["LANGUAGE_NAMES"] = i18n.LANGUAGE_NAMES
templates.env.globals["round_cost"] = metering.round_cost


def usage_meter(request: Request):
    """What is left of the signed-in professor's month of usage, or `None` when signed out.

    A template global rather than a value each route passes down, for the same reason
    `current_user` is one: the meter belongs to the nav, and forty routes remembering to
    include it is forty chances to forget. The ones that forgot would silently render a nav
    with no meter, which reads as "nothing spent" — the wrong answer, told confidently.

    One indexed SUM over a table that holds ~50 rows per professor per month. Cached on the
    request so a page that renders the nav twice does not query twice.

    🔴 Never raises. `current_professor` 401s when signed out, and an exception here would take
    down every page in the app to report an accounting total.
    """
    cached = getattr(request.state, "_usage_meter", ...)
    if cached is not ...:
        return cached
    meter = None
    try:
        if auth_mod.current_user(request) and not (paths.MODE == paths.DESKTOP and settings.gemini_api_key):
            from musai import metering

            with Session(engine) as sess:
                prof = current_professor(request, sess)
                meter = metering.credit(sess, prof.email)
    except Exception:                                            # noqa: BLE001
        meter = None
    request.state._usage_meter = meter
    return meter


templates.env.globals["usage_meter"] = usage_meter


def ai_off(request: Request) -> dict | None:
    """`{"reason", "label", "why"}` when the AI can't be used now, for the label at the top right. Like the meter, it
    never raises, and it only looks at what this computer knows."""
    cached = getattr(request.state, "_ai_off", ...)
    if cached is not ...:
        return cached
    off = None
    try:
        if auth_mod.current_user(request):
            from musai.ai import budget, gemini, refusals

            with Session(engine) as sess:
                prof = current_professor(request, sess)
                reason = gemini.known_stop() or budget.used_up(sess, prof.email)
            if reason in refusals.SHORT:
                off = {"reason": reason, "label": refusals.SHORT[reason], "why": refusals.EXPLAINED[reason]}
    except Exception:                                            # noqa: BLE001
        off = None
    request.state._ai_off = off
    return off


templates.env.globals["ai_off"] = ai_off
templates.env.globals["desktop_app"] = paths.MODE == paths.DESKTOP
templates.env.globals["cloud_app"] = paths.MODE == paths.CLOUD


if paths.MODE == paths.DESKTOP:
    from musai.desktop import account as desktop_account, control as desktop_control, preferences as desktop_preferences, updates as desktop_updates, win

    templates.env.globals["desktop_owner"] = lambda: bool(desktop_account.told().get("owner"))
    templates.env.globals["desktop_update"] = desktop_updates.now
    templates.env.globals["desktop_waiting"] = desktop_control.waiting
    templates.env.globals["desktop_choices"] = desktop_preferences.read
    templates.env.globals["desktop_startup_off"] = lambda: win.startup_command() is not None and not win.starts_with_windows()
templates.env.globals["app_version"] = VERSION_LABEL


@asynccontextmanager
async def lifespan(app: FastAPI):
    if paths.MODE == paths.DESKTOP:
        from musai.desktop import database
        database.prepare()
    else:
        # On local dev (SQLite): creates all tables on startup.
        # On Replit Postgres: Alembic migration handles it; init_db is a no-op.
        init_db()
    if paths.MODE == paths.CLOUD:
        yield  # no attachments, no browser, no scheduled work
        return
    # Course Assistant attachments are working material, deleted a day after they arrive.
    from musai.coursebuild import attachments
    attachments.sweep_now_and_then()
    # Which browser jobs drive, and its extra flags (BROWSER_CHANNEL, CHROMIUM_ARGS); none locally.
    from musai.automation import browser_flags
    if extra := browser_flags.install():
        logging.getLogger("uvicorn.error").info("Chromium launches with extra flags: %s", " ".join(extra))
    # The once-a-minute loop kept the database awake between visits (task 06). By default the
    # same checks run after signed-in requests instead; see the middleware below.
    late_monitor = None
    if settings.background_loop:
        from musai.coursedates.late_windows import monitor
        late_monitor = asyncio.create_task(monitor())
    try:
        yield
    finally:
        with suppress(Exception):  # the pages opened since the last check-in
            use_counts.keep()
        if late_monitor is not None:
            late_monitor.cancel()
            with suppress(asyncio.CancelledError):
                await late_monitor


app = FastAPI(
    title=BRAND_NAME,
    description="Moodle University System + AI — Professor Cockpit",
    lifespan=lifespan,
)

# Default-deny gate + the signed session cookie. The ordering trap lives in `install()`.
auth_mod.install(app)


#: Routes that need a professor's courses: left out of the cloud app.
cockpit = APIRouter()


#: A page that takes longer than this to answer is written to the hosting logs.
SLOW_RESPONSE_S = 5.0
_slow_log = logging.getLogger("uvicorn.error")


def _log_if_slow(request: Request, elapsed: float) -> None:
    """Name slow answers in the hosting logs: route pattern and seconds, no ids or query strings.

    Added when the first cloud progress cards refreshed only every 20–30 seconds (December 13,
    2026): a slow answer to a one-second poll means the whole server is short of CPU, not one
    job. `/work-hold` is slow on purpose and is left out.
    """
    route = getattr(request.scope.get("route"), "path", None) or "unmatched"
    if elapsed >= SLOW_RESPONSE_S and route != "/work-hold":
        _slow_log.warning("Slow response: %s %s took %.1f s", request.method, route, elapsed)


@app.middleware("http")
async def capture_http_errors(request: Request, call_next):
    started = monotonic()

    async def report(status, error_type=None):
        await run_in_threadpool(
            observability.http_error, route=getattr(request.scope.get("route"), "path", None),
            method=request.method, status=status, exception_type=error_type,
            elapsed_ms=round((monotonic() - started) * 1000),
        )

    with observability.trace_scope() as reference:
        request.state.diagnostics_request_id = reference
        try:
            response = await call_next(request)
        except Exception as error:
            await report(500, type(error).__name__)
            raise
        if response.status_code >= 500:
            await report(response.status_code)
        _log_if_slow(request, monotonic() - started)
        if paths.MODE == paths.DESKTOP and request.method != "GET" and 400 <= response.status_code < 500:
            # A button that did nothing. The page says it; the log says which one, without ids.
            _slow_log.warning("Refused: %s %s answered %d", request.method,
                              getattr(request.scope.get("route"), "path", None) or "unmatched", response.status_code)
        response.headers["X-Request-ID"] = reference
        if (request.method == "GET" and response.status_code == 200 and not request.headers.get("hx-request")
                and (user := (request.scope.get("session") or {}).get("user"))):
            use_counts.opened(user.get("email", ""), getattr(request.scope.get("route"), "path", None))
        # Scheduled grading and late windows are checked after a signed-in request, at most once
        # a minute, while the database is already awake for that visit. The session is read
        # after the inner middleware has decoded it.
        # The desktop app has its own scheduler, which asks first.
        if paths.MODE == paths.DEV and not settings.background_loop and (request.scope.get("session") or {}).get("user"):
            from musai.coursedates.late_windows import maybe_check_on_request
            maybe_check_on_request()
        return response


def _problem(request: Request, status: int, sentence: str, *, headers=None, reference: str = ""):
    """A page for the person who opened an address or sent a form. None for a script, htmx or the desktop app,
    which read the plain answer."""
    if "text/html" not in request.headers.get("accept", "") or request.headers.get("hx-request"):
        return None
    came_from = urlsplit(request.headers.get("referer", ""))
    back = (f"/{came_from.path.lstrip('/')}?{came_from.query}".rstrip("?")  # never "//other.site"
            if came_from.netloc == request.url.netloc else "")
    here = f"{request.url.path}?{request.url.query}".rstrip("?") if request.method == "GET" else ""
    try:
        return templates.TemplateResponse(request, "problem.html", {
            "status": status, "sentence": sentence, "reference": reference, "back": "" if back == here else back,
            "signed_out": auth_mod.current_user(request) is None,
        }, status_code=status, headers={**(headers or {}), "Cache-Control": "no-store"})
    except Exception:  # the page about a problem must not be a second one
        return None


@app.exception_handler(StarletteHTTPException)
async def refused(request: Request, error: StarletteHTTPException):
    if error.status_code >= 400 and not (error.headers or {}).get("Location"):
        said = "This page doesn't exist." if error.detail == "Not Found" else str(error.detail or "")
        if page := _problem(request, error.status_code, said, headers=error.headers):
            return page
    return await http_exception_handler(request, error)


@app.exception_handler(RequestValidationError)
async def not_valid(request: Request, error: RequestValidationError):
    return (_problem(request, 422, "MUS+AI didn't understand that address or form. Go back, reload the page and try again.")
            or await request_validation_exception_handler(request, error))


@app.exception_handler(Exception)
async def internal_error(request: Request, error: Exception):
    reference = getattr(request.state, "diagnostics_request_id", None)
    headers = {"X-Request-ID": reference} if reference else {}
    return (_problem(request, 500, "MUS+AI had a problem and couldn't finish. Try again in a moment.",
                     headers=headers, reference=reference or "")
            or PlainTextResponse("Internal Server Error", status_code=500, headers=headers))


@app.get("/health")
def health():
    return {"status": "ok", "app": "MUSAI"}


@app.get("/", response_class=HTMLResponse)
def home(request: Request, semester: str | None = None):
    """The landing page signed out; the cockpit signed in.

    Kept on `/` rather than split into `/` + `/cockpit` so that every existing link, bookmark
    and `href="/"` in the templates keeps working, and so signing in lands you where you were.
    """
    if paths.MODE == paths.DESKTOP and not auth_mod.current_user(request):
        return routes_desktop.sign_in_page(request)
    if not auth_mod.current_user(request):
        refused = request.query_params.get("auth_error") in ("domain", "student")
        return templates.TemplateResponse(
            request, "landing.html",
            {
                "request": request,
                "auth_configured": settings.auth_configured,
                "missing_config": auth_mod.missing_config(),
                "allowed_domain": settings.allowed_email_domain,
                "auth_error": request.query_params.get("auth_error"),
                "attempted": (request.scope.get("session") or {}).pop("attempted", None) if refused else None,
                "signed_out": request.query_params.get("signed_out"),
                "next": auth_mod._safe_next(request.query_params.get("next")),
            },
        )
    if paths.MODE == paths.CLOUD:  # it has no courses to show
        return RedirectResponse("/admin" if auth_mod.is_panel_owner(request) else "/about", status_code=303)
    if paths.MODE == paths.DESKTOP and not desktop_preferences.read()["checked"]:
        return RedirectResponse("/desktop/checkup", status_code=303)
    return _cockpit(request, semester)


def _inside(request: Request) -> bool:
    """Whether a public page gets the cockpit's menu. A professor still in review sees the public layout: the menu
    would only lead back to the "request sent" page."""
    if paths.MODE == paths.CLOUD or auth_mod.current_user(request) is None:
        return False
    with Session(engine) as sess:
        return access.may_use(sess, current_professor(request, sess).email)


@app.get("/about", response_class=HTMLResponse)
def about(request: Request):
    return templates.TemplateResponse(request=request, name="about.html", context={"signed_in": _inside(request)})


@app.get("/terms", response_class=HTMLResponse)
def terms(request: Request):
    """What a professor agrees to by using MUS+AI, and what happens with their data. Linked under every sign-in button."""
    return templates.TemplateResponse(request=request, name="terms.html", context={"signed_in": _inside(request)})


if paths.MODE == paths.CLOUD:
    @app.get("/install", response_class=HTMLResponse)
    def install(request: Request):
        """How to install the desktop app, and where a professor's data goes."""
        return templates.TemplateResponse(request=request, name="install.html",
                                          context={"allowed_domain": settings.allowed_email_domain})

    @app.get("/download")
    def download():
        """The newest installer. Here and not in the pages: only a real download wakes the database, which is billed
        by the time it is awake, and not every visit of a search engine."""
        from musai import releases, switches

        with Session(engine) as sess:
            address = releases.installer(switches.read(sess)["release"])
        if not address:
            raise HTTPException(404, "MUS+AI can't be downloaded yet.")
        return RedirectResponse(address, status_code=303, headers={"Cache-Control": "no-store"})


@app.get(auth_mod.PENDING_PATH, response_class=HTMLResponse)
def pending(request: Request):
    """The "request sent" page for a professor awaiting review, or whose access was removed.

    Opening it records the request: `current_professor` creates the pending row the owner sees
    in the admin panel's Requests tab.
    """
    user = auth_mod.current_user(request)
    if user is None:
        return RedirectResponse("/", status_code=303)
    with Session(engine) as sess:
        prof = current_professor(request, sess)
        if access.may_use(sess, prof.email):
            return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request=request, name="pending.html",
                                      context={"email": prof.email}, headers={"Cache-Control": "no-store"})


@app.get("/about/portrait.jpg")
def about_portrait():
    return FileResponse(FOUNDER_PORTRAIT, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


@cockpit.post("/cockpit/filters")
def save_cockpit_filters(request: Request, semester: str = Form(""), space: str = Form(""),
                         subject: str = Form(""), level: str = Form(""), faculty: str = Form(""),
                         intent: str = Form("apply")):
    filters = {"space": source_host(space), "subject": subject.strip()[:150],
               "level": level.strip()[:150], "faculty": faculty.strip()[:150]}
    with Session(engine) as sess:
        professor = current_professor(request, sess)
        if intent == "clear":
            filters = dict.fromkeys(COCKPIT_FILTERS, "")
        if filters["space"] == PORTAL or (filters["space"] == CAPACITACION
                                          and not capacitacion_access(professor, sess)):
            filters["space"] = ""
        period = resolve_semester(sess, semester) if semester else None
        # A saved current-period view follows the calendar when the next period begins.
        filters["semester"] = period.name if period and period.name != semester_window()[0] else ""
        insert = sqlite_insert if engine.dialect.name == "sqlite" else postgresql_insert
        statement = insert(ProfessorCockpitFilters).values(professor_id=professor.id, **filters)
        sess.execute(statement.on_conflict_do_update(index_elements=["professor_id"], set_=filters))
        sess.commit()
    query = urlencode({key: value for key, value in filters.items() if value})
    return RedirectResponse(f"/?{query}" if query else "/", status_code=303)


def _cockpit(request: Request, semester: str | None = None, *, error: str = "", username: str = ""):
    """Cockpit home for ONE professor, scoped to one semester.

    🔴 Two scopes, and both are load-bearing:

    * **By professor.** `courses_owned_by` replaced `courses_in` on 2026-08-14, when a second
      professor was about to sign in. `courses_in` returns every course in the semester
      regardless of owner — correct while the database had one user, and a cross-professor
      roster leak the moment it had two.
    * **By semester.** Group codes repeat every semester, so an unscoped list shows the same
      seven codes twice with no way to tell them apart.

    A professor with no courses yet is not an error state: the semester row is created from the
    calendar and the page offers to map their courses from Moodle.
    """
    with Session(engine, expire_on_commit=False) as sess:
        prof = current_professor(request, sess)
        query = request.query_params
        if any(key in query for key in COCKPIT_FILTERS):
            filters = {key: query.get(key, "").strip()[:150] for key in COCKPIT_FILTERS}
        else:
            saved = sess.get(ProfessorCockpitFilters, prof.id) if "refresh_job" not in query else None
            filters = {key: getattr(saved, key, "") for key in COCKPIT_FILTERS}
            if semester is None and saved:
                semester = saved.semester
        # The calendar decides which semester it is, so a professor signing in for the first
        # time on a fresh database still lands somewhere real. Existing rows are never rewritten.
        current = ensure_current_semester(sess)
        shown = resolve_semester(sess, semester) if semester else None
        with_courses = semester_ids_with_courses(sess, prof.id)
        if shown is None:
            shown = current
            if current.id not in with_courses:
                # Between terms: January's courses are already here in December.
                shown = sess.exec(select(Semester).where(Semester.id.in_(with_courses), Semester.starts_on > current.starts_on)
                                  .order_by(Semester.starts_on)).first() or current
        capacitacion = capacitacion_access(prof, sess)
        courses = [course for course in courses_owned_by(sess, prof.id, semester_id=shown.id)
                   if course.moodle_env != "staging" or capacitacion]
        enabled, _ = source_preferences(sess, prof)
        hosts = sorted((set(enabled) | {course_host(course) for course in courses}) - {"", PORTAL})
        from musai import professors as prof_store
        from musai.security import vault

        moodle_login = prof_store.credential_status(sess, prof.id)[prof_store.MOODLE]
        refresh_ready = vault.key_configured() and moodle_login["stored"]
        # A refresh that is running, or the one this page was just asked for: its progress goes above the courses.
        asked = query.get("refresh_job", "")
        work = jobs.get(int(asked), owner=prof.email) if asked.isdecimal() else jobs.running_for(prof.email, jobs.MAP_COURSES)
        if work and work["kind"] == jobs.MAP_COURSES:
            from musai.web.routes_transfer import _work_context

            work = _work_context(request, work, job_id=work["id"])
        else:
            work = None
        faculty_names = {entry.course_id: entry.name for entry in sess.exec(
            select(CourseFaculty).where(CourseFaculty.course_id.in_([c.id for c in courses]))
        )} if courses else {}

        removed_courses = my_courses.removed(sess, prof.id)

        # Only semesters this professor actually taught in — offering someone a dropdown of
        # terms they have no history in is an invitation to a blank page they cannot explain.
        mine = with_courses | {current.id, shown.id}
        all_semesters = sorted(
            (s for s in sess.exec(select(Semester)).all() if s.id in mine),
            key=lambda s: s.starts_on, reverse=True,
        )

    if filters["space"] not in hosts:
        filters["space"] = ""
    levels = sorted({course.cycle for course in courses if course.cycle})
    numbered_levels = sorted({course.level for course in courses if not course.cycle and course.level})
    filters_active = any(filters.values())
    courses = [course for course in courses
               if (not filters["space"] or course_host(course) == filters["space"])
               and (not filters["subject"] or _search_key(filters["subject"]) in _search_key(course.subject))
               and (not filters["level"] or str(course.cycle or course.level) == filters["level"])
               and (not filters["faculty"] or faculty_names.get(course.id) == filters["faculty"])]

    return templates.TemplateResponse(
        request, "index.html",
        {
            "request": request,
            "courses": courses,
            "professor": prof,
            "semester": shown,
            "semester_label": semester_label(shown.name, lang_mod.current(request)),
            "semesters": all_semesters,
            "moodle_hosts": hosts,
            "refresh_sources": enabled,
            "refresh_ready": refresh_ready,
            "vault_ready": vault.key_configured(),
            "moodle_login": moodle_login,
            "username": username or moodle_login["username"] or prof.moodle_username_guess,
            "error": error,
            "refresh": work,
            # Terms with courses besides the one on screen, so an empty one never looks like a loss.
            "removed_courses": bool(removed_courses),
            "other_terms": [term for term in all_semesters if term.id in with_courses and term.id != shown.id],
            "current_name": current.name,
            "development_host": CAPACITACION,
            "filters": filters,
            "filters_active": filters_active,
            "levels": levels,
            "numbered_levels": numbered_levels,
            "faculty_names": faculty_names,
            "faculties": sorted(set(faculty_names.values()), key=str.casefold),
        },
    )


def _search_key(value: str) -> str:
    return normalize("NFKD", value.casefold()).encode("ascii", "ignore").decode("ascii")


# Each mode imports only the pages it serves (musai/paths.py): the cloud app has no Playwright or
# pandas installed, and the desktop app has no admin panel or WhatsApp webhook of its own.
app.include_router(auth_mod.router)
if paths.MODE != paths.DESKTOP:
    app.include_router(auth_mod.google_router)
app.include_router(lang_mod.router)
app.include_router(pwa.router)

if paths.MODE != paths.DESKTOP:
    from musai.web import routes_admin

    app.include_router(routes_admin.router)

if paths.MODE != paths.CLOUD:
    from musai.web import (routes_content, routes_course, routes_dates, routes_gradebook, routes_grader,
                           routes_hub, routes_messages, routes_partial, routes_recovery, routes_settings,
                           routes_special_exams, routes_syllabus, routes_transfer, routes_weights, routes_work)

    app.include_router(cockpit)
    for pages in (routes_settings, routes_transfer, routes_course, routes_gradebook, routes_weights,
                  routes_content, routes_syllabus, routes_partial, routes_hub, routes_dates, routes_grader,
                  routes_recovery, routes_messages, routes_special_exams, routes_work):
        app.include_router(pages.router)

if paths.MODE == paths.CLOUD:
    from musai.web import limits, routes_app, routes_relay

    app.add_middleware(limits.BodyLimit)  # the last one added is the first to see a request
    app.include_router(routes_app.router)
    app.include_router(routes_relay.router)

if paths.MODE == paths.DESKTOP:
    from musai.web import routes_desktop

    app.include_router(routes_desktop.router)

if paths.MODE == paths.DEV:
    from musai.susai import webhook as susai_webhook

    app.include_router(susai_webhook.router)
