"""Settings ▸ Passwords — where a professor stores the logins MUSAI acts with.

Everything here is about one uncomfortable fact stated plainly rather than hidden: **MUSAI has
to be able to read these passwords.** Moodle has no delegation, no app password and no API
token for a teacher account, so the only way to act as someone is to type their password into
the login form. A hash cannot be typed into a form; therefore this is encryption, therefore it
is reversible, and therefore the page says so in the words a professor would use.

What the design does with that:

* The password field is **write-only**. There is no route that returns a stored secret, not
  even to its owner — the page can say *"stored, last worked 14:22"* and nothing more.
* **Delete is a real delete**, because it is the only way to withdraw consent, and a flag that
  leaves the row decryptable is not a withdrawal.
* **Test** signs in and immediately signs out, so *"is this password right?"* is answerable in
  fifteen seconds instead of at minute nine of a restore.
"""

from __future__ import annotations

import logging

from datetime import datetime

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import update
from sqlmodel import Session, select

from musai import i18n, jobs, metering, my_courses, paths, professors as prof_store, workspace_tabs
from musai.automation._log import safe_summary
from musai.config import settings
from musai.db import engine
from musai.grading import comments
from musai.models import Course, ProfessorCredential, ProfessorMoodleSources, Semester
from musai.moodle_spaces import (CAPACITACION, PORTAL, capacitacion_access, course_host, development_access, source_host,
                                 source_preferences)
from musai.security import vault
from musai.semesters import ensure_current_semester, resolve_semester
from musai.web.deps import current_professor
from musai.web.language import current as current_language

router = APIRouter(tags=["settings"])
# Same logger the rest of the app writes to, so these lines reach the hosting logs.
_browser_log = logging.getLogger("uvicorn.error")

#: Settings tabs, in nav order. A tab not listed here cannot be reached by URL — `_page`
#: falls back to the first — so a typo in a link lands on a real page instead of a blank one.
#:
#: ⚠️ Keys only, and the template owns what each one is CALLED. The keys are URL values
#: (`/settings?tab=usage`) that a professor may have bookmarked and that `docs/help/` cites, so
#: they stay English forever; the labels have to be translated, and a label translated here
#: would have to go through `t(variable)` in the template — which the translation audit cannot
#: see, so it would render English on a Spanish page with every check still green.
TABS = ("passwords", "moodle", "courses", "tabs", "usage", "language", "computer" if paths.MODE == paths.DESKTOP else "install")


def _templates():
    from musai.web.app import templates

    return templates


def _page(request: Request, *, notice: str = "", error: str = "", tab: str = "passwords",
          semester: str = "", refresh_job: int | None = None,
          moodle_selection: tuple[str, list[str]] | None = None):
    if tab not in TABS:
        tab = TABS[0]
    with Session(engine) as sess:
        prof = current_professor(request, sess)
        status = prof_store.credential_status(sess, prof.id)
        sources, source_options = source_preferences(sess, prof)
        periods = []
        current = None
        shown_period = None
        work = None
        if tab == "moodle":
            current = ensure_current_semester(sess)
            shown_period = (resolve_semester(sess, semester) if semester else None) or current
            period_ids = prof_store.semester_ids_with_courses(sess, prof.id) | {current.id, shown_period.id}
            periods = sess.exec(select(Semester).where(Semester.id.in_(period_ids))
                                .order_by(Semester.starts_on.desc())).all()
            job = jobs.get(refresh_job, owner=prof.email) if refresh_job else None
            if job and job["kind"] == jobs.MAP_COURSES:
                from musai.web.routes_transfer import _work_context

                work = _work_context(request, job, job_id=job["id"])
        # 🔴 Scoped to `prof.email`, not to a shared constant. The whole point of the Usage tab
        # is that a professor sees THEIR spend; an unscoped rollup would show them the faculty's.
        shown = workspace_tabs.shown(sess, prof.id) if tab == "tabs" else ()
        comments_on, forum_private = comments.wanted(sess, prof.id), comments.private(sess, prof.id)
        spend = metering.credit(sess, prof.email) if tab == "usage" else None
        mine = _my_courses(sess, prof) if tab == "courses" else None
    computer = None
    if tab == "computer":
        from musai.web.routes_desktop import computer_settings

        computer = computer_settings(prof.email)
    mode, checked = moodle_selection or ("portal" if not sources or PORTAL in sources else "direct", sources)
    return _templates().TemplateResponse(
        request, "settings.html",
        {
            "request": request,
            "professor": prof,
            "credentials": status,
            "systems": prof_store.SYSTEMS,
            "moodle_sources": sources,
            "moodle_source_options": sorted((set(source_options) | (set(checked) - {CAPACITACION}))
                                            - {"", PORTAL}),
            "moodle_mode": mode,
            "moodle_checked": checked,
            "moodle_portal": PORTAL,
            "moodle_portal_down": settings.moodle_portal_down,
            "moodle_development": development_access(prof),
            "moodle_periods": periods,
            "moodle_period": shown_period,
            "moodle_current_period": current,
            "moodle_refresh": work,
            "development_host": CAPACITACION,
            "vault_ready": vault.key_configured(),
            "username_guess": prof.moodle_username_guess,
            "notice": notice,
            "error": error,
            "tab": tab,
            "tabs": TABS,
            "course_tabs": workspace_tabs.OPTIONAL,
            "shown": shown,
            "comments_on": comments_on,
            "forum_comments_private": forum_private,
            "spend": spend,
            "mine": mine,
            "computer": computer,
            "computer_key": bool(settings.gemini_api_key),
            "usage_enforced": settings.usage_enforce,
            # 🔴 The RAW column, not the resolved language. The Language tab has to be able to
            # say "you have never chosen" — which is a different state from "you chose
            # English", and the only one from which a future change of default may move you.
            "stored_language": prof.language,
        },
    )


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, notice: str = "", error: str = "", tab: str = "passwords",
                  semester: str = "", refresh_job: int | None = None):
    return _page(request, notice=notice, error=error, tab=tab, semester=semester, refresh_job=refresh_job)


@router.post("/settings/tabs")
def save_tabs(request: Request, shown: list[str] = Form([])):
    """Which course tabs are in the menu besides the three that always are."""
    with Session(engine) as sess:
        professor = current_professor(request, sess)
        workspace_tabs.save(sess, professor.id, shown, actor=professor.email)
        sess.commit()
    notice = i18n.translate("Tabs saved.", current_language(request))
    return RedirectResponse(f"/settings?tab=tabs&notice={_q(notice)}", status_code=303)


@router.post("/settings/comments")
def save_comments(request: Request, send: bool = Form(False), forum_private: bool = Form(False),
                  forum_choice: bool = Form(False), tab: str = Form("tabs", max_length=20)):
    """Whether MUS+AI's comments go to the students with their marks, and whether the ones in forums are private.
    `tab` is where the checkboxes live. An unchecked box isn't sent, so `forum_choice` says the form had that one: a
    form without it never makes forum comments public."""
    with Session(engine) as sess:
        professor = current_professor(request, sess)
        comments.save(sess, professor.id, send, actor=professor.email,
                      forum_private=forum_private if forum_choice else None)
        sess.commit()
        public = not comments.private(sess, professor.id)
    language = current_language(request)
    notice = (i18n.translate("Students will get only their mark.", language) if not send else
              i18n.translate("Students will get a comment with their mark.", language) if not public else
              i18n.translate("Students will get a comment with their mark. In forums, the whole group can read it.", language))
    return RedirectResponse(f"/settings?tab={tab if tab in TABS else TABS[0]}&notice={_q(notice)}", status_code=303)


@router.post("/settings/moodle")
def save_moodle_sources(request: Request, sources: list[str] = Form([]), add_host: str = Form(""),
                        mode: str = Form(""), semester: str = Form(""), intent: str = Form("save")):
    direct = list(dict.fromkeys(source_host(value) for value in sources))
    if not mode:
        mode = "portal" if PORTAL in direct else "direct"
    direct = [host for host in direct if host != PORTAL]
    if mode == "direct" and add_host.strip():
        direct = list(dict.fromkeys([*direct, source_host(add_host)]))
    selection = (mode, direct)
    with Session(engine) as sess:
        professor = current_professor(request, sess)
        if (mode not in ("portal", "direct") or (mode == "direct" and not direct)
                or "" in direct or PORTAL in direct):
            return _page(request, tab="moodle", semester=semester, moodle_selection=selection,
                         error="Choose at least one supported UACH Moodle space.")
        # Keep the direct checkboxes when the professor switches to the portal.
        enabled = [PORTAL, *direct] if mode == "portal" else direct
        if intent == "refresh":
            current = ensure_current_semester(sess)
            period = resolve_semester(sess, semester) if mode == "direct" and semester else current
            if period is None:
                return _page(request, tab="moodle", semester=semester, moodle_selection=selection,
                             error="Choose an academic period to refresh.")
            credentials = prof_store.credential_status(sess, professor.id)
            if not vault.key_configured() or not credentials[prof_store.MOODLE]["stored"]:
                return _page(request, tab="moodle", semester=semester, moodle_selection=selection,
                             error="Save your Moodle password before refreshing courses.")
            professor_id, email, period_id, semester = professor.id, professor.email, period.id, period.name
        record = sess.get(ProfessorMoodleSources, professor.id)
        if record is None:
            record = ProfessorMoodleSources(professor_id=professor.id, hosts=" ".join(enabled))
        else:
            record.hosts = " ".join(enabled)
        sess.add(record)
        sess.commit()

    target = f"/settings?tab=moodle&semester={_q(semester)}"
    if intent == "refresh":
        from musai.web.routes_transfer import start_course_refresh

        job_id = start_course_refresh(professor_id, email, period_id, semester,
                                      [PORTAL] if mode == "portal" else direct)
        target += f"&refresh_job={job_id}#moodle-refresh"
    return RedirectResponse(target, status_code=303)


@router.post("/settings/moodle/reset")
def reset_moodle_sources(request: Request):
    """Forget this professor's saved Moodle spaces: back to the presets (aulas1, virtual3).

    Only the saved choice goes. Courses, their data and passwords stay; Capacitación courses
    are hidden until capacitacion.uach.mx is added again (`capacitacion_access`).
    """
    with Session(engine) as sess:
        professor = current_professor(request, sess)
        record = sess.get(ProfessorMoodleSources, professor.id)
        if record is not None:
            sess.delete(record)
            sess.commit()
    notice = i18n.translate("Moodle spaces reset to the presets.", current_language(request))
    return RedirectResponse(f"/settings?tab=moodle&notice={_q(notice)}", status_code=303)


def _my_courses(sess: Session, professor) -> dict:
    """The Courses tab: `spaces`, the courses in MUS+AI by term and Moodle space, and `removed`, the ones taken out."""
    from musai.coursedates import upcoming

    terms = {term.id: term for term in sess.exec(select(Semester)).all()}
    allowed = capacitacion_access(professor, sess)
    waiting: dict[int, int] = {}
    for task in upcoming.tasks(sess, professor):
        waiting[task.course.id] = waiting.get(task.course.id, 0) + (task.state == "scheduled")

    def row(course):
        return {"course": course, "term": terms.get(course.semester_id), "host": course_host(course),
                "scheduled": waiting.get(course.id, 0), **my_courses.saved(sess, course)}

    spaces: dict[tuple, list] = {}
    for course in prof_store.courses_owned_by(sess, professor.id):
        if course.moodle_env != "staging" or allowed:
            spaces.setdefault((course.semester_id, course_host(course)), []).append(row(course))
    newest = sorted(spaces, key=lambda key: (terms[key[0]].starts_on if key[0] in terms else datetime.min.date(), key[1]), reverse=True)
    return {"spaces": [{"term": terms.get(key[0]), "host": key[1], "rows": spaces[key]} for key in newest],
            "removed": [row(course) for course in my_courses.removed(sess, professor.id)]}


def _courses_tab(request: Request, *, notice: str = "", error: str = "", **values) -> RedirectResponse:
    text = i18n.translate(notice or error, current_language(request), **values)
    return RedirectResponse(f"/settings?tab=courses&{'notice' if notice else 'error'}={_q(text)}", status_code=303)


@router.post("/settings/courses/remove")
def remove_courses(request: Request, course: list[int] = Form([]), forget: str = Form("")):
    """Take the chosen courses out of MUS+AI. Moodle and SEGA are not touched."""
    with Session(engine, expire_on_commit=False) as sess:
        professor = current_professor(request, sess)
        chosen = [found for course_id in dict.fromkeys(course) if (found := prof_store.owns(sess, professor.id, course_id))]
        if not chosen:
            return _courses_tab(request, error=my_courses.NONE_CHOSEN)
        done = 0
        for found in chosen:
            try:
                my_courses.remove(sess, professor, found)
                if forget == "yes":
                    my_courses.forget(sess, professor, found)
            except my_courses.Busy as busy:
                sess.rollback()
                return _courses_tab(request, error=my_courses.BUSY, group=busy.group)
            done += 1
    if done == 1:
        return _courses_tab(request, notice=my_courses.OUT, group=chosen[0].group_code)
    return _courses_tab(request, notice=my_courses.MANY_OUT, count=done)


@router.post("/settings/courses/{course_id}/back")
def bring_course_back(request: Request, course_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor = current_professor(request, sess)
        course = _removed(sess, professor, course_id)
        my_courses.bring_back(sess, professor, course)
    return _courses_tab(request, notice=my_courses.BACK, group=course.group_code)


@router.post("/settings/courses/{course_id}/forget")
def forget_course(request: Request, course_id: int):
    """Delete what MUS+AI saved from a course that is already out. It can't be undone; the page says so first."""
    with Session(engine, expire_on_commit=False) as sess:
        professor = current_professor(request, sess)
        course = _removed(sess, professor, course_id)
        my_courses.forget(sess, professor, course)
    return _courses_tab(request, notice=my_courses.FORGOTTEN, group=course.group_code)


def _removed(sess: Session, professor, course_id: int) -> Course:
    course = sess.get(Course, course_id)
    if course is None or course.removed_by != professor.id:
        raise HTTPException(404, "No such course.")
    return course


@router.post("/settings/passwords/{system}")
def save_password(request: Request, system: str,
                  username: str = Form(""), password: str = Form("")):
    """Store or replace one credential. The password is encrypted before anything is written."""
    with Session(engine) as sess:
        prof = current_professor(request, sess)
        try:
            prof_store.store_credential(sess, prof.id, system,
                                        username=username, password=password)
        except vault.VaultUnavailable as e:
            # A configuration problem, not the professor's mistake — say which value is missing
            # rather than blaming the input. Nothing was stored.
            return _page(request, error=str(e))
        except ValueError as e:
            return _page(request, error=str(e))
    label = prof_store.SYSTEM_INFO[system]["label"]
    return RedirectResponse(
        url=f"/settings?notice={_q(i18n.translate('{system} password saved. Test it to be sure it works.', current_language(request), system=label))}",
        status_code=303)


@router.post("/settings/passwords/{system}/delete")
def delete_password(request: Request, system: str):
    with Session(engine) as sess:
        prof = current_professor(request, sess)
        had = prof_store.delete_credential(sess, prof.id, system)
    label = prof_store.SYSTEM_INFO.get(system, {}).get("label", system)
    msg = (i18n.translate("{system} password deleted.", current_language(request), system=label) if had else
           i18n.translate("No {system} password was stored.", current_language(request), system=label))
    return RedirectResponse(url=f"/settings?notice={_q(msg)}", status_code=303)


@router.post("/settings/passwords/{system}/test", response_class=HTMLResponse)
def test_password(request: Request, system: str, source: str = Form("")):
    """Sign in, confirm the dashboard renders, sign out. Read-only; nothing is written anywhere.

    Runs as a background job like every other browser task, because a campusvirtual login is
    ten to twenty seconds and an HTTP request that blocks that long is how a professor learns
    to distrust the app.
    """
    from musai.web.routes_transfer import _job_fragment

    with Session(engine) as sess:
        prof = current_professor(request, sess)
        prof_id, email = prof.id, prof.email
        enabled, _ = source_preferences(sess, prof)

    if system == prof_store.SEGA:
        lang = current_language(request)
        job_id = jobs.start(jobs.CREDENTIAL_CHECK, owner=email, params={"system": system},
                            work=lambda jid: _check_sega(jid, prof_id, lang))
        return _job_fragment(request, job_id, email)
    if system != prof_store.MOODLE:
        return _job_fragment(request, None, email, error="Choose Moodle or SEGA.")

    host = source_host(source) if source else (enabled[0] if len(enabled) == 1 else "")
    if host not in enabled:
        return _job_fragment(request, None, email, error="Choose a Moodle space to check.")
    job_id = jobs.start(
        jobs.CREDENTIAL_CHECK, owner=email, params={"system": system},
        work=lambda jid: _check_moodle(jid, prof_id, email, source=host),
    )
    return _job_fragment(request, job_id, email)


def _check_moodle(job_id: int, professor_id: int, email: str, *, source: str = PORTAL) -> dict:
    """Log in as this professor and confirm the dashboard appears. No writes, no navigation."""
    from musai.mapping import read_tiles
    from musai.models import Professor

    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine) as sess:
        prof = sess.get(Professor, professor_id)

    try:
        tiles = read_tiles(prof, source=source, headless=True, on_step=step)
    except Exception as exc:
        _browser_log.warning("Moodle sign-in check failed on %s: %s", source, safe_summary(exc))
        from musai.automation.credentials import CredentialsMissing
        from musai.automation.moodle_direct import SignInRefused, trouble

        if isinstance(exc, CredentialsMissing):
            return {"ok": False, "error": str(exc)}
        # Only Moodle's own refusal counts against the password: no internet says nothing about it.
        if isinstance(exc, SignInRefused):
            with Session(engine) as sess:
                prof_store.mark_used(sess, professor_id, prof_store.MOODLE, ok=False)
        return {"ok": False, "error": trouble(exc, source)}

    with Session(engine) as sess:
        prof_store.mark_used(sess, professor_id, prof_store.MOODLE, ok=True)
    step(f"Signed in — {len(tiles)} course(s) visible on the dashboard")
    return {"ok": True, "tiles": len(tiles),
            "sample": [t.subject for t in tiles[:4]]}


def _check_sega(job_id: int, professor_id: int, lang: str) -> dict:
    from musai.automation.sega_exams import check_sign_in

    def tr(text):
        return i18n.translate(text, lang)

    with Session(engine) as sess:
        credential = prof_store.get_credential(sess, professor_id, prof_store.SEGA)
        if credential is None:
            return {"ok": False, "error": tr("Save your SEGA password first.")}
        token, username = credential.secret_enc, credential.username
    jobs.update(job_id, step=tr("Signing in to SEGA…"))
    try:
        check_sign_in(username, vault.decrypt(token))
    except Exception:
        return {"ok": False, "error": tr("Could not sign in to SEGA with the saved password.")}

    now = datetime.utcnow()
    with Session(engine) as sess:
        result = sess.execute(update(ProfessorCredential).where(
            ProfessorCredential.professor_id == professor_id,
            ProfessorCredential.system == prof_store.SEGA,
            ProfessorCredential.secret_enc == token,
        ).values(last_used_at=now, last_ok_at=now))
        sess.commit()
        if result.rowcount != 1:
            return {"ok": False, "error": tr("The saved password changed during the check. Try again.")}
    return {"ok": True}


def _q(text: str) -> str:
    from urllib.parse import quote

    return quote(text)
