"""Course grading queue, draft review, and assignment inventory."""

from __future__ import annotations

import hmac
from threading import Lock
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from playwright.sync_api import Error as BrowserError
from sqlmodel import Session

from musai import i18n, jobs
from musai.audit import log as audit_log
from musai.automation import credentials
from musai.config import settings
from musai.coursedates import store as dates_store
from musai.db import engine
from musai.grading import activity_grader, activity_writer, automatic, comments, drafts as grading_drafts, methods, queue, status
from musai.grading.ingest import protected_activity_ids
from musai.models import Activity, Course, Professor
from musai.moodle_spaces import course_host
from musai.web import activity_views
from musai.web.app import templates
from musai.web.deps import owned_course
from musai.web.language import current


router = APIRouter()
JOB_KIND = jobs.ACTIVITY_INVENTORY
ZERO_KINDS = (jobs.ACTIVITY_ZERO_DRYRUN, jobs.ACTIVITY_ZERO_APPLY)
QUEUE_KIND = "activity_grading_queue"
STATUS_KIND = "activity_grading_status"
_queue_lock = Lock()
_PRIVATE = {"Cache-Control": "private, no-store"}


def _activity(sess: Session, course: Course, activity_id: int) -> Activity:
    activity = sess.get(Activity, activity_id)
    if activity is None or activity.course_id != course.id:
        raise HTTPException(404, "No such activity.")
    return activity


def _target(course_id: int, activity_id: int) -> str:
    return f"{course_id}:{activity_id}"


def _detail_context(request: Request, sess: Session, course: Course, activity: Activity,
                    professor: Professor, **extra) -> dict:
    overrides, detected = methods.activity_settings(sess, course.id, dates_store.snapshot(sess, course.id))
    grading = methods.describe(activity, overrides, detected)
    return {
        "request": request,
        "course": course,
        "activity": activity,
        "professor": professor,
        "moodle_host": course_host(course),
        "grading_method": grading,
        "grading_methods": methods.LABELS,
        "method_csrf": _queue_csrf(professor, course),
        "return_to": _setup_return(course.id, request.query_params.get("back", "")),
        "selected_method": grading["override"],
        "guide_value": activity.rubric or "",
        **extra,
    }


def _setup_return(course_id, location):
    base = f"/courses/{course_id}"
    fallback = f"{base}/grader"
    if len(location) > 4096 or "\\" in location or any(ord(char) < 32 for char in location):
        return fallback
    try:
        parts = urlsplit(location)
    except ValueError:
        return fallback
    if (parts.scheme or parts.netloc or parts.fragment
            or parts.path not in {fallback, f"{base}/activities", f"{base}/workspace/content"}):
        return fallback
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _queue_csrf(professor, course):
    message = f"grading-queue:{professor.id}:{course.id}".encode()
    return hmac.digest(settings.session_secret.encode(), message, "sha256").hex()


def _queue_job(professor, course_id, job_id):
    job = jobs.get(job_id, owner=professor.email)
    if not job or job["kind"] not in {QUEUE_KIND, STATUS_KIND} or job["params"].get("target") != course_id:
        raise HTTPException(404, "No such grading run.")
    return job


def _render_queue(request, professor, course, records, *, filters=None, selection=None, job=None, drafts=None):
    filters = filters or {}
    status_job = job if job and job["kind"] == STATUS_KIND else None
    params = {"job_id": job["id"]} if job and not status_job else {}
    return templates.TemplateResponse(request=request, name="course_grader.html", context={
        "course": course, "rows": queue.filtered(records, filters), "selection": selection,
        "job": None if status_job else job, "status_job": status_job,
        "draft_jobs": drafts or {},
        "setup_return": (f"/courses/{course.id}/workspace/content" if selection
                         else activity_views.url(course.id, "grader", filters, **params)),
        **activity_views.context(professor, course, "grader", records, filters),
        "csrf": _queue_csrf(professor, course), "moodle_host": course_host(course),
        "run_records": {str(row["activity"].id): row for row in records},
        **_review(professor, None if status_job else job),
    }, headers=_PRIVATE)


def _review(professor, job=None) -> dict:
    """For the page: whether comments go to students, and what saving this preview's drafts needs (`drafts_seal`)."""
    with Session(engine) as sess:
        audience = comments.audience(sess, professor.id)
    context = {"comments_on": audience[0], "forum_comments_private": audience[1], "comment_limit": comments.LIMIT}
    if job and grading_drafts.ready(job):
        context["drafts_seal"] = grading_drafts.seal(job, settings.session_secret, audience)
    return context


def _status_progress(request, course, *, job=None, notice=""):
    refreshed = []
    if job and job["status"] == "done":
        checked = job["result"].get("activities", {})
        activity_ids = {str(activity_id) for activity_id in job["params"]["activities"]}.intersection(checked)
        with Session(engine, expire_on_commit=False) as sess:
            records = [row for row in queue.rows(sess, course.id)
                       if str(row["activity"].id) in activity_ids]
            refreshed = status.for_course(sess, course, records)
    return templates.TemplateResponse(request=request, name="grading_status_progress.html", context={
        "course": course, "status_job": job, "notice": notice, "status_cells": refreshed,
        "grading_status_labels": status.STATE_LABELS,
    }, headers=_PRIVATE)


@router.get("/courses/{course_id}/grader", response_class=HTMLResponse)
def grader_home(request: Request, course_id: int, job_id: int | None = None):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        records = status.for_course(sess, course, queue.rows(sess, course.id))
        filters = activity_views.load(sess, professor.id, course.id, "grader", request.query_params)
    job = _queue_job(professor, course_id, job_id) if job_id else None
    drafts = {}
    for recent in jobs.recent(owner=professor.email, kind=QUEUE_KIND, limit=40):
        if recent["params"].get("target") != course_id or recent["status"] != "done":
            continue
        for activity_id, result in recent["result"].get("activities", {}).items():
            if result.get("plans"):
                drafts.setdefault(activity_id, recent["id"])
    return _render_queue(request, professor, course, records, filters=filters, job=job, drafts=drafts)


def grading_prompt(request, sess, professor, course, prompt):
    records = status.for_course(sess, course, queue.rows(sess, course.id))
    selection = queue.from_prompt(prompt, records)
    selected = [row for row in records if row["activity"].id in selection["ids"]]
    return _render_queue(request, professor, course, selected, selection=selection)


@router.post("/courses/{course_id}/grader/run")
async def run_queue(request: Request, course_id: int, csrf: str = Form(""), run: str = Form(""),
                    selection: str = Form("", max_length=10000), student: str = Form("", max_length=160),
                    visible_ids: str | None = Form(None, max_length=20000),
                    confirm_grading: str = Form("", max_length=64)):
    form = await request.form()
    single_grade = run.startswith("grade:")
    apply = run == "grade_selected" or single_grade
    checking = run == "check_status"
    inline = checking and request.headers.get("HX-Request") == "true"
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        if not hmac.compare_digest(csrf.encode(), _queue_csrf(professor, course).encode()):
            raise HTTPException(403, "Reload Grades and try again.")
        if apply and confirm_grading != run:
            raise HTTPException(409, i18n.translate("Review and confirm grading before saving marks.", current(request)))
        if run == "grade_filtered":
            raise HTTPException(409, "Reload Grades before grading the selected activities.")
        filters = (activity_views.values(form, tab="grader") if selection else
                   activity_views.load(sess, professor.id, course.id, "grader", form))
        records = status.for_course(sess, course, queue.rows(sess, course_id))
        selected = queue.filtered(records, filters)
        requested = selection or visible_ids
        if requested is not None:
            activity_ids = set(requested.split(","))
            selected = [row for row in selected if str(row["activity"].id) in activity_ids]
        if not checking and run not in {"filtered", "grade_selected"}:
            activity_id = run.removeprefix("grade:")
            selected = [row for row in selected if str(row["activity"].id) == activity_id
                        and (not single_grade or row["action"] == "draft")]
        if checking:
            targets = {row["activity"].id: status.binding(course, row["activity"])
                       for row in selected if row["status_checkable"]}
        else:
            targets = {row["activity"].id: (row["action"], row["activity"].moodle_cmid, row["activity"].moodle_modname)
                       for row in selected if row["action"] == "draft" or (row["action"] == "check" and not (apply and student.strip()))}
        if not targets:
            if inline:
                return _status_progress(request, course, notice="empty")
            raise HTTPException(409, "Choose an activity that can be graded.")
    with _queue_lock:
        active_status = jobs.running_for(professor.email, STATUS_KIND, target=course_id)
        if active_status or jobs.running_for(professor.email, QUEUE_KIND, target=course_id):
            if inline:
                if active_status and set(active_status["params"]["activities"]) == set(targets):
                    return _status_progress(request, course, job=active_status)
                return _status_progress(request, course, notice="busy")
            raise HTTPException(409, "A grading check is already running for this course.")
        if apply and jobs.course_busy(course_id):
            raise HTTPException(409, jobs.COURSE_BUSY)
        if checking:
            params = {"target": course_id, "activities": list(targets), "one_student": bool(student.strip()),
                      "mode": "status", "origin": "grades"}
            job_id = jobs.start(STATUS_KIND, owner=professor.email, params=params,
                                work=lambda jid: _run_status(jid, professor.id, course_id, targets))
        else:
            job_id = _start_queue(professor, course, targets, student.strip(), apply=apply)
    if inline:
        return _status_progress(request, course, job=_queue_job(professor, course_id, job_id))
    return RedirectResponse(activity_views.url(course_id, "grader", filters, job_id=job_id),
                            status_code=303, headers=_PRIVATE)


def grading_mode(targets: dict, *, apply: bool) -> str:
    """What a grading run does, recorded in its parameters (Codex, December 19, 2026): "live" saves
    marks in Moodle, "preview" drafts them and saves nothing, "gradebook_check" only reads Moodle's
    marks into the Gradebook, and "preview_and_check" does both of the last two."""
    if apply:
        return "live"
    actions = {target[0] for target in targets.values()}
    return {"draft": "preview", "check": "gradebook_check"}.get(actions.pop(), "preview") if len(actions) == 1 \
        else "preview_and_check"


def _start_queue(professor, course, targets, student, *, apply, origin="grades", approved=None):
    """Start a grading run. The caller holds `_queue_lock` and checked that none is running.

    `targets` is `{activity_id: (action, cmid, modname)}`, re-checked by the job against the course's
    rows when it starts. Shared by the Grades page and the Course Assistant (task 23 step 4).
    `approved` holds the previewed marks to save as they are (`approved_marks`)."""
    params = {"target": course.id, "activities": list(targets), "one_student": bool(student),
              "mode": grading_mode(targets, apply=apply), "origin": origin,
              "targets": {str(activity_id): list(target) for activity_id, target in targets.items()}}
    if apply:
        params["live_grading"] = True
    scope = (course_host(course), course.moodle_course_id)
    professor_id, course_id = professor.id, course.id
    return jobs.start(QUEUE_KIND, owner=professor.email, params=params,
                      work=lambda jid: _run_queue(jid, professor_id, course_id, scope, targets, student, apply=apply,
                                                   approved=approved), writes=course.id if apply else None)


def approved_marks(job, course, targets) -> dict | None:
    """The marks a preview drafted, ready to save as shown. None when they are gone or incomplete."""
    if (not job or job["kind"] != QUEUE_KIND or job["status"] != "done" or job["params"].get("target") != course.id
            or job["result"].get("applied")):
        return None
    outcomes = (job.get("result") or {}).get("activities") or {}
    marks = {activity_id: outcomes.get(str(activity_id)) or {} for activity_id in targets}
    if not all(mark.get("plans") and all(plan.get("matricula") for plan in mark["plans"]) for mark in marks.values()):
        return None
    return {key: {"plans": mark["plans"], "unavailable": mark.get("unavailable") or []} for key, mark in marks.items()}


def _free(professor, course) -> bool:
    return not (jobs.running_for(professor.email, STATUS_KIND, target=course.id)
                or jobs.running_for(professor.email, QUEUE_KIND, target=course.id))


def preview_from_chat(professor, course, targets, student):
    """The Grades page's own preview, asked in the chat (task 23 step 4). None when a grading run or check is
    already running."""
    with _queue_lock:
        return _start_queue(professor, course, targets, student, apply=False, origin="assistant") \
            if _free(professor, course) else None


def save_preview(professor, course, preview: int, targets, student, *, origin, refusal):
    """The live run for a preview the professor just confirmed. None when the course is busy.

    One lock covers it all, the same one a change to a draft takes: reading the drafts, checking that they are the
    ones on the professor's screen (`refusal(job, audience)` says why not), starting with those very drafts, and
    marking the preview as used. Read in two steps, another tab could change a confirmed mark in between (found in
    review, December 30, 2026). Raises `grading_drafts.Refused`."""
    with _queue_lock:
        job = jobs.get(preview, owner=professor.email) if preview else None
        approved = approved_marks(job, course, targets)
        if approved is None:
            raise grading_drafts.Refused(grading_drafts.GONE)
        with Session(engine) as sess:
            audience = comments.audience(sess, professor.id)
        if reason := refusal(job, audience):
            raise grading_drafts.Refused(reason)
        if not _free(professor, course) or jobs.course_busy(course.id):
            return None
        # Who reads the comments is settled here too: a change in Settings from now on can only narrow it.
        approved = {key: mark | {"plans": comments.settle(mark["plans"], *audience)} for key, mark in approved.items()}
        run = _start_queue(professor, course, targets, student, apply=True, origin=origin, approved=approved)
        jobs.update(preview, result={"applied": run})
        return run


def preview_drafts(professor, course, activities, student, on_step, identity=None):
    """`{activity_id: result}`: the Grades page's preview for these activities. Saves nothing in Moodle.

    Shared with the Course Assistant's grading card (task 23 step 4). Raises `CredentialsMissing`."""
    results = {}
    identity = identity or credentials.resolve_for_professor(professor)
    with Session(engine) as sess:
        in_recovery = protected_activity_ids(sess, course.id)
        send, forum_private = comments.audience(sess, professor.id)
    for activity in activities:
        if activity.id in in_recovery:
            results[str(activity.id)] = {"state": "unavailable", "reason": automatic.IN_RECOVERY}
            continue
        try:
            draft = automatic.drafter(activity.moodle_modname).draft(course, activity, identity, owner=professor.email,
                                 is_admin=professor.is_admin, student=student, on_step=on_step, for_save=True,
                                 **comments.asked(send, activity.moodle_modname, forum_private))
        except activity_grader.InventoryRefused as exc:
            results[str(activity.id)] = {"state": "unavailable", "reason": str(exc)}
        except (BrowserError, RuntimeError):
            results[str(activity.id)] = {"state": "unavailable"}
        else:
            results[str(activity.id)] = {"state": "drafted" if draft["plans"] else "no_pending", **draft}
    return results


def _run_status(job_id, professor_id, course_id, targets):
    with Session(engine, expire_on_commit=False) as sess:
        professor = sess.get(Professor, professor_id)
        course = sess.get(Course, course_id)
        if not professor or not course or course.professor_id != professor_id:
            return {"ok": False, "error": "The selected course is unavailable."}
        current = {row["activity"].id: row["activity"] for row in queue.rows(sess, course_id)}
        activities = [current[activity_id] for activity_id in targets if activity_id in current
                      and status.binding(course, current[activity_id]) == targets[activity_id]]
    if not activities:
        return {"ok": False, "status_error": "mapping",
                "error": "The selected activity mappings changed. Check them again."}
    jobs.update(job_id, step="Opening the course in Moodle…", result={"stage": "opening"})
    checked = 0

    def step(message):
        nonlocal checked
        checked += 1
        jobs.update(job_id, step=message, result={"stage": "checking", "activity": checked,
                                                  "total": len(activities)})

    try:
        identity = credentials.resolve_for_professor(professor)
        counts = status.read(course, activities, identity, on_step=step)
    except credentials.CredentialsMissing:
        return {"ok": False, "status_error": "credentials",
                "error": "Save your Moodle login in Settings and try again."}
    except (BrowserError, RuntimeError):
        return {"ok": False, "error": "Moodle could not open the selected course for a grading check."}
    results = {str(activity_id): {"state": "changed"} for activity_id in targets}
    jobs.update(job_id, step="Updating the activity statuses…", result={"stage": "saving"})
    results.update(status.save(engine, course, targets, counts))
    return {"ok": True, "activities": results}


def _run_queue(job_id, professor_id, course_id, scope, targets, student, *, apply=False, approved=None):
    from musai.web.routes_course import _gradebook_work

    def step(message):
        jobs.update(job_id, step=message)

    with Session(engine, expire_on_commit=False) as sess:
        professor = sess.get(Professor, professor_id)
        course = sess.get(Course, course_id)
        if not (professor and course and course.professor_id == professor_id
                and scope == (course_host(course), course.moodle_course_id)):
            return {"ok": False, "error": "The selected course changed. Run a new grading check."}
        current = {row["activity"].id: row for row in queue.rows(sess, course_id)}
        records = []
        for activity_id, target in targets.items():
            row = current.get(activity_id)
            if row is None:
                continue
            activity = row["activity"]
            if target == (row["action"], activity.moodle_cmid, activity.moodle_modname):
                records.append(row)
    results = {str(activity_id): {"state": "changed"} for activity_id in targets}
    drafts = [row["activity"] for row in records if row["action"] == "draft"]
    moodle = [row["activity"] for row in records if row["action"] == "check"]
    try:
        identity = credentials.resolve_for_professor(professor) if drafts else None
    except credentials.CredentialsMissing:
        return {"ok": False, "error": "Save your Moodle login in Settings and try again."}
    if apply:
        return automatic.run(engine, job_id, professor, course, records, results, identity, student,
                             lambda ids, **options: _gradebook_work(job_id, professor_id, course_id, ids, **options),
                             approved=approved)
    if drafts:
        results.update(preview_drafts(professor, course, drafts, student, step, identity))
    if moodle:
        try:
            checked = _gradebook_work(job_id, professor_id, course_id, [activity.id for activity in moodle])
        except (BrowserError, RuntimeError, ValueError):
            checked = {"ok": False}
        matched = checked.get("matched_activity_ids", ())
        for activity in moodle:
            results[str(activity.id)] = {"state": "gradebook" if activity.id in matched else "unavailable"}
    return {"ok": True, "activities": results}


@router.get("/courses/{course_id}/grader/runs/{job_id}", response_class=HTMLResponse)
def queue_status(request: Request, course_id: int, job_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        job = _queue_job(professor, course_id, job_id)
        if job["kind"] == STATUS_KIND:
            return _status_progress(request, course, job=job)
        records = {str(row["activity"].id): row for row in queue.rows(sess, course_id)}
    headers = {**_PRIVATE, "HX-Refresh": "true"} if job["params"].get("live_grading") and job["status"] == "done" else _PRIVATE
    return templates.TemplateResponse(request=request, name="grader_run.html", context={
        "course": course, "job": job, "run_records": records, "grading_status_labels": status.STATE_LABELS,
        "csrf": _queue_csrf(professor, course), "moodle_host": course_host(course), **_review(professor, job),
    }, headers=headers)


def _open_preview(request, sess, course_id, job_id, csrf):
    professor, course = owned_course(request, sess, course_id)
    if not hmac.compare_digest(csrf.encode(), _queue_csrf(professor, course).encode()):
        raise HTTPException(403, "Reload Grades and try again.")
    job = _queue_job(professor, course_id, job_id)
    if job["kind"] != QUEUE_KIND or not grading_drafts.ready(job):
        raise HTTPException(409, i18n.translate(grading_drafts.GONE, current(request)))
    return professor, course, job


async def _sent(request: Request) -> set[str]:
    """The fields that came in the form. FastAPI reads an empty one as if it had not been sent."""
    return set(await request.form())


@router.post("/courses/{course_id}/grader/runs/{job_id}/draft")
def edit_draft(request: Request, course_id: int, job_id: int, csrf: str = Form(""), activity_id: int = Form(0),
               draft: int = Form(-1), mark: str | None = Form(None, max_length=20),
               comment: str | None = Form(None, max_length=20_000), sent: set[str] = Depends(_sent)):
    """Change one draft of a preview: its mark, its comment to the student, or both. Nothing goes to Moodle.

    A field that isn't sent stays as it is; an empty comment sends only the mark."""
    mark, comment = (value or "" if name in sent else None for name, value in (("mark", mark), ("comment", comment)))
    with _queue_lock, Session(engine, expire_on_commit=False) as sess:
        professor, course, job = _open_preview(request, sess, course_id, job_id, csrf)
        activities = job["result"]["activities"]
        plans = (activities.get(str(activity_id)) or {}).get("plans") or []
        if not 0 <= draft < len(plans):
            raise HTTPException(404, "No such draft.")
        try:
            plans[draft] = grading_drafts.change(plans[draft], mark=mark, comment=comment)
        except grading_drafts.Refused as exc:
            raise HTTPException(422, i18n.translate(exc.text, current(request), **exc.values)) from None
        jobs.update(job_id, result={"activities": activities})
    if request.headers.get("HX-Request") == "true":
        return queue_status(request, course_id, job_id)
    return RedirectResponse(f"/courses/{course_id}/grader?job_id={job_id}#grading-results", status_code=303, headers=_PRIVATE)


@router.post("/courses/{course_id}/grader/runs/{job_id}/save")
def save_drafts(request: Request, course_id: int, job_id: int, csrf: str = Form(""), seal: str = Form("", max_length=64),
                confirm_grading: str = Form("", max_length=64)):
    """Save a preview's drafts in Moodle, as the page showed them. Each writer reads the work again first and leaves
    alone what changed or was graded since."""
    def refuse(text):
        return HTTPException(409, i18n.translate(text, current(request)))

    with Session(engine, expire_on_commit=False) as sess:
        professor, course, job = _open_preview(request, sess, course_id, job_id, csrf)
        if confirm_grading != "save":
            raise refuse(grading_drafts.CONFIRM)
        results = job["result"]["activities"]
        targets = {int(key): tuple(target) for key, target in job["params"]["targets"].items()
                   if (results.get(key) or {}).get("plans")}
        rows = {row["activity"].id: row for row in queue.rows(sess, course.id)}
        if any(key not in rows or target != (rows[key]["action"], rows[key]["activity"].moodle_cmid,
                                             rows[key]["activity"].moodle_modname) for key, target in targets.items()):
            raise refuse(grading_drafts.CHANGED)

    def other(job, audience):
        same = hmac.compare_digest(seal.encode(), grading_drafts.seal(job, settings.session_secret, audience).encode())
        return "" if same else grading_drafts.STALE

    try:
        run = save_preview(professor, course, job_id, targets, "one student" if job["params"].get("one_student") else "",
                           origin="grades", refusal=other)
    except grading_drafts.Refused as exc:
        raise refuse(exc.text) from None
    if run is None:
        raise refuse("A grading check is already running for this course.")
    return RedirectResponse(f"/courses/{course_id}/grader?job_id={run}", status_code=303, headers=_PRIVATE)


@router.get("/courses/{course_id}/activities/{activity_id}/grader",
            response_class=HTMLResponse)
def grader_detail(request: Request, course_id: int, activity_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        activity = _activity(sess, course, activity_id)
        context = _detail_context(
            request, sess, course, activity, professor,
            saved=request.query_params.get("saved") == "1",
            method_saved=request.query_params.get("saved") == "method",
        )
        return templates.TemplateResponse(request=request, name="course_grader_activity.html",
                                          context=context, headers=_PRIVATE)


@router.post("/courses/{course_id}/activities/{activity_id}/grader/method")
def save_activity_method(request: Request, course_id: int, activity_id: int,
                         csrf: str = Form(""), method: str = Form("")):
    with Session(engine) as sess:
        professor, course = owned_course(request, sess, course_id)
        activity = _activity(sess, course, activity_id)
        if not hmac.compare_digest(csrf.encode(), _queue_csrf(professor, course).encode()):
            raise HTTPException(403, "Reload the grading setup and try again.")
        try:
            methods.set_override(sess, activity.id, method)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/activities/{activity_id}/grader?saved=method#grading-method",
                            status_code=303)


@router.post("/courses/{course_id}/activities/{activity_id}/grader/setup",
             response_class=HTMLResponse)
def save_setup(request: Request, course_id: int, activity_id: int,
               moodle_ref: str | None = Form(None), guide: str = Form(""),
               method: str | None = Form(None), csrf: str = Form(""), back: str = Form("")):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        activity = _activity(sess, course, activity_id)
        if not hmac.compare_digest(csrf.encode(), _queue_csrf(professor, course).encode()):
            raise HTTPException(403, "Reload the grading setup and try again.")
        destination = _setup_return(course.id, back)
        guide = guide.strip()
        try:
            if len(guide) > 20_000:
                raise ValueError("The grading guide is longer than 20,000 characters.")
            cmid = None
            if moodle_ref is not None:
                if activity.moodle_modname not in (None, "assign"):
                    raise ValueError("Choose a Moodle assignment to link here.")
                cmid = activity_grader.parse_assignment_ref(moodle_ref, expected_host=course.moodle_server or "")
            if method is not None:
                methods.set_override(sess, activity.id, "" if method == "detect" else method)
        except ValueError as exc:
            context = _detail_context(request, sess, course, activity, professor, error=str(exc),
                                      return_to=destination, guide_value=guide, selected_method=method,
                                      moodle_ref=moodle_ref)
            return templates.TemplateResponse(request=request, name="course_grader_activity.html",
                                              context=context, status_code=422, headers=_PRIVATE)
        if cmid is not None:
            if not activity.moodle_cmid:
                activity.ai_gradable = True
            activity.moodle_cmid = cmid
            activity.moodle_modname = "assign"
        activity.rubric = guide or None
        sess.add(activity)
        sess.commit()

    return RedirectResponse(destination, status_code=303, headers=_PRIVATE)


@router.post("/courses/{course_id}/activities/{activity_id}/grader/guide/remove")
def remove_guide(request: Request, course_id: int, activity_id: int):
    with Session(engine) as sess:
        _, course = owned_course(request, sess, course_id)
        activity = _activity(sess, course, activity_id)
        activity.rubric = None
        sess.add(activity)
        sess.commit()
    return RedirectResponse(
        f"/courses/{course_id}/activities/{activity_id}/grader?saved=1",
        status_code=303,
    )


@router.post("/courses/{course_id}/activities/{activity_id}/grader/refresh",
             response_class=HTMLResponse)
def refresh_inventory(request: Request, course_id: int, activity_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        activity = _activity(sess, course, activity_id)
        if not activity.moodle_cmid:
            raise HTTPException(409, "Save the Moodle assignment link first.")
        owner, professor_id = professor.email, professor.id

    target = _target(course_id, activity_id)
    running = jobs.running_for(owner, JOB_KIND, target=target)
    if running:
        return templates.TemplateResponse(request, "grader_inventory.html", {
            "request": request, "job": running, "course_id": course_id,
            "activity_id": activity_id,
        })

    def work(job_id: int) -> dict:
        def step(message: str) -> None:
            jobs.update(job_id, step=message)

        with Session(engine, expire_on_commit=False) as worker_sess:
            prof = worker_sess.get(Professor, professor_id)
            c = worker_sess.get(Course, course_id)
            a = worker_sess.get(Activity, activity_id)
            if (prof is None or c is None or a is None or
                    c.professor_id != prof.id or a.course_id != c.id):
                raise activity_grader.InventoryRefused(
                    "The owned course/activity disappeared before the job started.")
            identity = credentials.resolve_for_professor(prof)
            return activity_grader.read_assignment(
                course=c, activity=a, identity=identity, headless=True, on_step=step)

    job_id = jobs.start(JOB_KIND, owner=owner, params={
        "target": target, "course_id": course_id, "activity_id": activity_id,
    }, work=work)
    job = jobs.get(job_id, owner=owner)
    return templates.TemplateResponse(request, "grader_inventory.html", {
        "request": request, "job": job, "course_id": course_id,
        "activity_id": activity_id,
    })


@router.get("/courses/{course_id}/activities/{activity_id}/grader/jobs/{job_id}",
            response_class=HTMLResponse)
def inventory_job(request: Request, course_id: int, activity_id: int, job_id: int):
    with Session(engine) as sess:
        professor, course = owned_course(request, sess, course_id)
        _activity(sess, course, activity_id)
    job = jobs.get(job_id, owner=professor.email)
    if (job is None or job["kind"] != JOB_KIND or
            str(job["params"].get("target")) != _target(course_id, activity_id)):
        raise HTTPException(404, "No such job.")
    return templates.TemplateResponse(request, "grader_inventory.html", {
        "request": request, "job": job, "course_id": course_id,
        "activity_id": activity_id,
    })


def _audit_zero(*, owner: str, course: Course, activity: Activity,
                result: dict, dry_run: bool) -> None:
    """Record counts and outcome, never the roster names carried by a dry-run result."""
    detail = {key: result.get(key) for key in (
        "mode", "outcome", "reason", "target_count", "verified_count",
        "unverified_count", "before_deadline", "deadline", "roster_fingerprint",
    ) if result.get(key) is not None}
    with Session(engine) as sess:
        audit_log(sess, "moodle_assignment_zero_batch", actor=owner,
                  target=f"course:{course.id} activity:{activity.id} cmid:{activity.moodle_cmid}",
                  env=course.moodle_env, dry_run=dry_run, detail=detail)
        sess.commit()


@router.post("/courses/{course_id}/activities/{activity_id}/grader/zeros/dry-run",
             response_class=HTMLResponse)
def zero_dry_run(request: Request, course_id: int, activity_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        activity = _activity(sess, course, activity_id)
        if not activity.moodle_cmid:
            raise HTTPException(409, "Save the Moodle assignment link first.")
        owner, professor_id = professor.email, professor.id

    target = _target(course_id, activity_id)
    running = jobs.running_for(owner, jobs.ACTIVITY_ZERO_DRYRUN, target=target)
    if running:
        return templates.TemplateResponse(request, "grader_zero_job.html", {
            "request": request, "job": running, "course_id": course_id,
            "activity_id": activity_id,
        })

    def work(job_id: int) -> dict:
        def step(message: str) -> None:
            jobs.update(job_id, step=message)

        with Session(engine, expire_on_commit=False) as worker_sess:
            prof = worker_sess.get(Professor, professor_id)
            c = worker_sess.get(Course, course_id)
            a = worker_sess.get(Activity, activity_id)
            if (prof is None or c is None or a is None or
                    c.professor_id != prof.id or a.course_id != c.id):
                raise activity_grader.InventoryRefused(
                    "The owned course/activity disappeared before the job started.")
            identity = credentials.resolve_for_professor(prof)
            inventory = activity_grader.read_assignment(
                course=c, activity=a, identity=identity, headless=True, on_step=step)
            plan = activity_writer.build_zero_plan(
                inventory, timezone=settings.timezone)
            step(f"Review {plan['target_count']} proposed zero grades for missing submissions.")
            _audit_zero(owner=owner, course=c, activity=a, result=plan, dry_run=True)
            return plan

    job_id = jobs.start(jobs.ACTIVITY_ZERO_DRYRUN, owner=owner,
                        params={"target": target, "course_id": course_id,
                                "activity_id": activity_id}, work=work)
    return templates.TemplateResponse(request, "grader_zero_job.html", {
        "request": request, "job": jobs.get(job_id, owner=owner),
        "course_id": course_id, "activity_id": activity_id,
    })


@router.post("/courses/{course_id}/activities/{activity_id}/grader/zeros/apply",
             response_class=HTMLResponse)
def apply_zero_plan(request: Request, course_id: int, activity_id: int,
                    plan_job_id: str = Form(...), confirm: str = Form(""),
                    confirm_early: str = Form("")):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        activity = _activity(sess, course, activity_id)
        owner, professor_id = professor.email, professor.id
    try:
        approved_job_id = int(plan_job_id)
    except (TypeError, ValueError):
        raise HTTPException(400, "The approved zero-grade plan id is invalid.")
    plan_job = jobs.get(approved_job_id, owner=owner)
    if (plan_job is None or plan_job["kind"] != jobs.ACTIVITY_ZERO_DRYRUN or
            plan_job["status"] != "done" or
            str(plan_job["params"].get("target")) != _target(course_id, activity_id) or
            plan_job["result"].get("mode") != "zero_dryrun"):
        raise HTTPException(409, "Review and approve a current zero-grade plan first.")
    if confirm != "save":
        raise HTTPException(409, "The live Moodle save was not explicitly confirmed.")
    if plan_job["result"].get("before_deadline") and confirm_early != "yes":
        raise HTTPException(
            409, "The deadline has not passed; confirm the separate early-zero warning.")

    target = _target(course_id, activity_id)
    running = jobs.running_for(owner, jobs.ACTIVITY_ZERO_APPLY, target=target)
    if running:
        return templates.TemplateResponse(request, "grader_zero_job.html", {
            "request": request, "job": running, "course_id": course_id,
            "activity_id": activity_id,
        })

    def work(job_id: int) -> dict:
        def step(message: str) -> None:
            jobs.update(job_id, step=message)

        expected = jobs.get(approved_job_id, owner=owner)
        if expected is None:
            raise activity_grader.InventoryRefused("The approved zero-grade plan disappeared.")
        with Session(engine, expire_on_commit=False) as worker_sess:
            prof = worker_sess.get(Professor, professor_id)
            c = worker_sess.get(Course, course_id)
            a = worker_sess.get(Activity, activity_id)
            if (prof is None or c is None or a is None or
                    c.professor_id != prof.id or a.course_id != c.id):
                raise activity_grader.InventoryRefused(
                    "The owned course/activity disappeared before the job started.")
            identity = credentials.resolve_for_professor(prof)
            result = activity_writer.write_zero_plan(
                course=c, activity=a, identity=identity,
                expected_plan=expected["result"], timezone=settings.timezone,
                allow_before_deadline=(confirm_early == "yes"),
                headless=True, on_step=step)
            _audit_zero(owner=owner, course=c, activity=a, result=result, dry_run=False)
            return result

    job_id = jobs.start(jobs.ACTIVITY_ZERO_APPLY, owner=owner,
                        params={"target": target, "course_id": course_id,
                                "activity_id": activity_id,
                                "approved_job_id": approved_job_id}, work=work, writes=course_id)
    return templates.TemplateResponse(request, "grader_zero_job.html", {
        "request": request, "job": jobs.get(job_id, owner=owner),
        "course_id": course_id, "activity_id": activity_id,
    })


@router.get("/courses/{course_id}/activities/{activity_id}/grader/zero-jobs/{job_id}",
            response_class=HTMLResponse)
def zero_job(request: Request, course_id: int, activity_id: int, job_id: int):
    with Session(engine) as sess:
        professor, course = owned_course(request, sess, course_id)
        _activity(sess, course, activity_id)
    job = jobs.get(job_id, owner=professor.email)
    if (job is None or job["kind"] not in ZERO_KINDS or
            str(job["params"].get("target")) != _target(course_id, activity_id)):
        raise HTTPException(404, "No such job.")
    return templates.TemplateResponse(request, "grader_zero_job.html", {
        "request": request, "job": job, "course_id": course_id,
        "activity_id": activity_id,
    })
