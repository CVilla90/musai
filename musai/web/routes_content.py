"""Review and approve Course Assistant actions for the open Moodle course."""

import functools
import hashlib
import hmac
import json
import logging
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from threading import Lock
from time import monotonic, time
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from playwright.sync_api import Error as BrowserError
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import Session

from musai import access, activitymap, activitysync, audit, i18n, jobs, metering, use_counts
from musai.ai import budget, gemini, refusals
from musai.assistant import course_audit, course_dates, course_forms, course_gradebook, course_mapping, course_reader
from musai.automation.credentials import CredentialsMissing, resolve_for_professor
from musai.automation.moodle_direct import MoodleSourceError
from musai.automation.restore import RestoreAborted
from musai.config import settings
from musai.coursebuild import (
    activity_backup, activity_catalog, activity_restore, attachments, content_activities, content_agent, content_changes, content_history,
    content_lesson, content_snapshots,
    content_moodle, content_resume, label_text, syllabus,
)
from musai.coursedates.discover import snapshot_from_editor
from musai.db import engine
from musai.grading import gradebook_prompt
from musai.grading.queue import is_grading_prompt
from musai.messaging import scheduled as scheduled_messages
from musai.models import JobRequest, Professor, ProfessorContentPreferences
from musai.moodle_spaces import CAPACITACION, PORTAL, capacitacion_access, course_host, development_access
from musai.professors import owns
from musai.web.deps import owned_course
from musai.web.language import current

router = APIRouter(prefix="/courses/{course_id}/content-assistant")
KIND = "content_assistant"
_CREATED_MODULES = activity_catalog.BRANCHES.keys()
_start_lock = Lock()
# Pause requests, by job id. In memory on purpose: the worker thread and the request that asks
# for the pause share this process, and a job a restart ended is already stopped (task 10).
_pausing: set[int] = set()
_pausing_lock = Lock()
_log = logging.getLogger("uvicorn.error")


def trace(job_id, event, *, message=None, result=None, **details):
    payload = {"job_id": job_id, "event": event, **details}
    _log.info("Content %s", json.dumps(payload, sort_keys=True))
    if event == "moodle_request" and details["status"] < 400:
        return
    fields = {"event": payload}
    if result is not None:
        fields["result"] = result
    if message:
        fields["step"] = message
    if event == "quiz_created":
        fields["result"] = {"partial_quiz": {"id": details["quiz_id"], "attached": 0,
                                             "total": details["question_count"]}}
    elif event == "question_attached":
        fields["result"] = {"partial_quiz_progress": details["question_index"]}
    if event == "activity_container_created":
        fields["result"] = {"partial_activity": {"id": details["activity_id"], "module": details["module"]}}
    jobs.update(job_id, **fields)


def owner_pilot(professor, course):
    """The owner's local development workspace in Capacitación: content may start visible, and
    the course-162 pilot extras apply. Everyone else authors there as in a production course."""
    return course.moodle_env == "staging" and development_access(professor)


def authoring_enabled(professor, course):
    """May this professor create and change content in this course through the Course Assistant?

    Any approved professor, in their own course, while `COURSE_AUTHORING` is on, on a Moodle
    host (not the Campus Virtual portal) or in Capacitación once they have added it in Settings
    (owner decision, December 14, 2026). Ownership itself is checked by every route before
    this. New content is always hidden; removals need two confirmations. The owner's local
    development workspace keeps its pilot rules (`owner_pilot`).
    """
    if owner_pilot(professor, course):
        return True
    if course.moodle_env == "staging":
        if not capacitacion_access(professor):
            return False
    elif course.moodle_env != "prod" or course_host(course) in ("", PORTAL, CAPACITACION):
        return False
    if not settings.course_authoring or course.professor_id != professor.id:
        return False
    return access.status_of(professor) == access.APPROVED or not settings.access_review


def enabled(professor, course):
    moodle_id = str(course.moodle_course_id)
    if not (moodle_id.isascii() and moodle_id.isdecimal() and int(moodle_id) > 0):
        return False
    if course.moodle_env == "staging":
        return authoring_enabled(professor, course)
    return course.moodle_env == "prod" and course_host(course) not in ("", PORTAL, CAPACITACION)


def _review_host(review):
    return review.get("moodle_host", CAPACITACION)


def _require_review_target(course, review):
    if course_host(course) != _review_host(review) or str(course.moodle_course_id) != review["moodle_id"]:
        raise content_agent.ReviewError("The Moodle course or space changed. Request a new proposal.")


def context(sess, professor, course):
    saved = sess.get(ProfessorContentPreferences, professor.id)
    return {
        "hidden": saved.hidden if saved else True,
        "auto_approve": saved.auto_approve if saved else False,
        "csrf": _csrf(professor.id, course.id),
        "assistant_url": f"/courses/{course.id}/content-assistant",
        "content_timezone": settings.timezone,
        "content_origin": f"https://{course_host(course)}",
        "content_authoring": authoring_enabled(professor, course),
        "content_always_hidden": not owner_pilot(professor, course),
        "content_moodle_ready": enabled(professor, course),
        "content_input_limit": syllabus.MAX_TEXT,
        "content_activity_catalog": activity_catalog.BRANCHES,
        "content_tones": content_agent.TONES,
        "chat_actions": course_forms.available(professor, course) if enabled(professor, course) else [],
        "ai_off_labels": refusals.SHORT, "chat_action_labels": course_forms.LABELS, "chat_action_groups": course_forms.GROUPS,
    }


def _csrf(professor_id, course_id):
    return hmac.digest(settings.session_secret.encode(),
                       f"content:{professor_id}:{course_id}".encode(), "sha256").hex()


def _scope(request, sess, course_id, csrf=None, *, authoring=False):
    professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    if not enabled(professor, course) or (authoring and not authoring_enabled(professor, course)):
        raise HTTPException(404, "The Course Assistant is unavailable for this course.")
    if csrf is not None and not hmac.compare_digest(csrf, _csrf(professor.id, course.id)):
        raise HTTPException(403, "Reload Course Assistant and try again.")
    return professor, course


def _snapshot_key(professor, course):
    return content_snapshots.key(professor.email, course.id, course_host(course),
                                 authoring=authoring_enabled(professor, course), pilot=owner_pilot(professor, course))


def _read_course(professor, course):
    """Read the course for the cache: what a proposal starts from, and the activity chooser."""
    allow_authoring = authoring_enabled(professor, course)
    with content_moodle.connect(int(course.moodle_course_id), resolve_for_professor(professor),
                                host=course_host(course)) as site:
        site.authoring = allow_authoring
        site.pilot_allowed = owner_pilot(professor, course)
        snapshot = site.snapshot()
        chooser = site.activity_chooser() if allow_authoring and snapshot.get("introduction_authoring") else None
    return snapshot, chooser


def _drops_course_copies(apply):
    """Writes make the cached course stale: drop it when the write ends, however it ends."""
    @functools.wraps(apply)
    def run(job_id, professor_id, course_id, *args, **kwargs):
        try:
            return apply(job_id, professor_id, course_id, *args, **kwargs)
        finally:
            content_snapshots.forget(course_id)
    return run


def _save_preferences(sess, professor_id, hidden, auto_approve):
    insert = sqlite_insert if sess.get_bind().dialect.name == "sqlite" else pg_insert
    values = {"hidden": hidden, "auto_approve": auto_approve}
    stmt = insert(ProfessorContentPreferences).values(professor_id=professor_id, **values)
    sess.execute(stmt.on_conflict_do_update(index_elements=["professor_id"], set_=values))
    sess.commit()


def _job(owner, course_id, job_id):
    job = jobs.get(job_id, owner=owner)
    if job is None or job["kind"] != KIND or job["params"].get("target") != course_id:
        raise HTTPException(404, "No such Content proposal.")
    return _present(job)


class AiStopped(content_agent.ReviewError):
    """The AI can't be used now. The chat then offers what works without it (`course_forms`)."""

    def __init__(self, reason: str):
        super().__init__(refusals.explain(reason, "You have reached today's AI limit. Try again tomorrow."))
        self.reason = reason


def _present(job):
    """Add what the page needs: whether a restart cut the job off, and what may be done next."""
    job["interrupted"] = job["result"].get("decision") in ("approve", "auto") and jobs.interrupted(job)
    if job["interrupted"]:
        job["running"] = job["stale"] = False
        job["result"] = {**job["result"], "ok": False, "check_moodle": True,
                         "error": "MUS+AI restarted while this proposal was being applied."}
    job["can_continue"] = _can_continue(job)
    job["feedback"] = use_counts.strip(job, job.get("owner", ""))
    with _pausing_lock:
        job["pausing"] = job["id"] in _pausing
    job["can_pause"] = (job["running"] and not job["stale"] and not job["pausing"]
                        and job["result"].get("checkpoint") is not None)
    return job


def _can_continue(job):
    result = job["result"]
    checkpoint = result.get("checkpoint")
    done = len(result.get("completed", []))
    return ((job["status"] == "failed" or job.get("interrupted")) and checkpoint is not None
            and result.get("decision") in ("approve", "auto")
            and checkpoint["count"] == done < len(result["proposal"]["actions"]))


def _pause_wanted(job_id):
    with _pausing_lock:
        return job_id in _pausing


def request_pause(owner):
    """Ask this professor's running batch builds to stop after their current step (sign-out)."""
    asked = 0
    for job in jobs.recent(owner=owner, kind=KIND, limit=25):
        if job["running"] and not job["stale"] and job["result"].get("checkpoint") is not None:
            with _pausing_lock:
                _pausing.add(job["id"])
            asked += 1
    return asked


def page_job(owner, course_id, job_id=None):
    if job_id is not None:
        return _job(owner, course_id, job_id)
    # Skip jobs for other courses. The pilot stores course IDs in the shared job parameters.
    job = next((j for j in jobs.recent(owner=owner, kind=KIND, limit=25)
                if j["params"].get("target") == course_id), None)
    return _present(job) if job else None


def _backup_result(job):
    if job["status"] == "done":
        return next((action for action in job["result"].get("completed", [])
                     if action["kind"] == "backup_activity"), None)
    return None


def recent_activity_backups(professor, course):
    if not authoring_enabled(professor, course):
        return []
    items = []
    for job in jobs.recent(owner=professor.email, kind=KIND, limit=25):
        result = _backup_result(job) if job["params"].get("target") == course.id else None
        if result and activity_backup.archive_path(professor.id, course.id, job["id"]).is_file():
            items.append({**result, "job_id": job["id"], "finished_at": job["finished_at"]})
    return items


def _redirect(course_id, job_id, *, busy=False):
    return RedirectResponse(f"/courses/{course_id}/workspace/content?proposal={job_id}{'&busy=1' * busy}#content-proposal",
                            status_code=303)


@router.post("/preferences", status_code=204)
def preferences(request: Request, course_id: int, csrf: str = Form(...),
                hidden: bool = Form(False), auto_approve: bool = Form(False)):
    with Session(engine) as sess:
        professor, _ = _scope(request, sess, course_id, csrf, authoring=True)
        _save_preferences(sess, professor.id, hidden, auto_approve)
    return Response(status_code=204)


@router.post("/warm", status_code=204)
def warm(request: Request, course_id: int, csrf: str = Form(...)):
    """Read the course in the background while the professor types. Read-only; idempotent."""
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = _scope(request, sess, course_id, csrf)
        sess.expunge_all()
    content_snapshots.warm(_snapshot_key(professor, course), lambda: _read_course(professor, course))
    attachments.sweep_now_and_then()
    return Response(status_code=204)


@router.post("/dictate")
def dictate(request: Request, course_id: int, csrf: str = Form(...), audio: UploadFile | None = File(None)):
    """What the professor said, as text for the box. The recording is not kept, and nothing is sent to the chat."""
    from musai.assistant import dictation

    def answer(status, text="", error=""):
        return JSONResponse({"text": text, "error": i18n.translate(error, language) if error else ""}, status,
                            headers={"Cache-Control": "no-store"})

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        actor, language = professor.email, current(request)
    recording = audio.file.read(dictation.MAX_BYTES + 1) if audio else b""
    try:
        if len(recording) > dictation.MAX_BYTES:
            raise dictation.Unusable(dictation.BAD)
        dictation.check(recording)
    except dictation.Unusable as problem:
        return answer(422, error=str(problem))
    with Session(engine) as sess:
        allowed, reason = budget.check(sess, actor, is_admin=access.is_owner(actor))
        sess.commit()
    if not allowed:
        return answer(429, error=refusals.explain(reason, "You have reached today's AI limit. Try again tomorrow."))
    text, result = dictation.write_down(recording)
    if result.calls:
        with Session(engine) as sess:
            budget.record(sess, actor, result)
            sess.commit()
        metering.record_safely(actor, "assistant_dictation", requests=result.calls, tokens_in=result.tokens_in,
                               tokens_out=result.tokens_out, model=result.model)
    if text:
        return answer(200, text=text[:syllabus.MAX_TEXT])
    return answer(502, error=dictation.NOTHING if result.ok else refusals.explain(result.reason, dictation.FAILED))


@router.post("/propose")
def propose(request: Request, course_id: int, prompt: str = Form(..., max_length=syllabus.MAX_TEXT),
            csrf: str = Form(...), hidden: bool = Form(False), auto_approve: bool = Form(False),
            picture: UploadFile | None = File(None), files: list[UploadFile] | None = File(None),
            new_conversation: bool = Form(False)):
    prompt = prompt.replace("\r\n", "\n").strip()
    if not prompt:
        raise HTTPException(422, "Describe what you want to create.")
    # The composer has one attach button: a picture among its files travels as the picture.
    uploads = [upload for upload in (picture, *(files or [])) if upload is not None and upload.filename]
    pictures = [u for u in uploads if attachments.is_picture(u.filename, u.content_type)]
    documents = [u for u in uploads if u not in pictures]
    if pictures or documents:
        if documents and syllabus.plans_from_file(prompt):
            return _plan_from_files(request, course_id, prompt, csrf, documents)
        # An attachment means course content: skip the dates, Gradebook, grading and syllabus readers.
        return _propose_content(request, course_id, prompt, csrf, hidden, auto_approve,
                                pictures[0] if pictures else None, documents=documents,
                                extra_pictures=len(pictures) > 1, new_conversation=new_conversation)
    if course_reader.looks_like_question(prompt):
        # The keyword routes below are commands. A question that names a category, a period or a
        # date ("what categories does Parcial 1 have?") goes to the chat, where the router decides.
        return _propose_content(request, course_id, prompt, csrf, hidden, auto_approve,
                                new_conversation=new_conversation)
    from musai.coursedates.editor import assistant_request
    date_request = assistant_request(prompt)
    if date_request:
        from musai.web.routes_dates import assistant_dates
        with Session(engine, expire_on_commit=False) as sess:
            professor, course = owned_course(request, sess, course_id, allow_testing=True)
            if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
                raise HTTPException(403, "Reload Course Assistant and try again.")
            return assistant_dates(request, sess, professor, course, date_request)
    # "Gradebook: …" and "grade …" requests used to leave for their pages here; they are chat turns
    # now (task 23 step 3 turn B and step 4), in `_propose`.
    pasted = syllabus.pasted_syllabus(prompt)
    if pasted or syllabus.wants_syllabus(prompt):
        from musai.web import routes_syllabus

        with Session(engine, expire_on_commit=False) as sess:
            professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        instruction, source = pasted if pasted else (prompt, "")
        return routes_syllabus.request_upload(request, professor, course, instruction, pasted_text=source)
    return _propose_content(request, course_id, prompt, csrf, hidden, auto_approve,
                            new_conversation=new_conversation)


def _form_lists(professor, course, action):
    """`(lists, "")`, or `({}, why this form can't be used now)`."""
    try:
        return course_forms.options(action, professor, course, lambda: _contents(professor, course)), ""
    except (course_forms.FormError, content_agent.ReviewError, MoodleSourceError, CredentialsMissing) as exc:
        return {}, str(exc)
    except BrowserError:
        return {}, "Moodle did not respond. Try preparing the proposal again."


@router.get("/form/{action}")
def action_form(request: Request, course_id: int, action: str):
    """One action's form, opened in the chat. It may read the course from Moodle first; it writes nothing."""
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = _scope(request, sess, course_id)
        values = context(sess, professor, course)
    if action not in values["chat_actions"]:
        raise HTTPException(404, "The Course Assistant is unavailable for this course.")
    lists, error = _form_lists(professor, course, action)
    return templates.TemplateResponse(request, "content_form.html", {
        "request": request, "course": course, "action": action, "lists": lists, "error": error, **values,
    }, headers={"Cache-Control": "private, no-store"})


@router.post("/form/{action}")
def send_form(request: Request, course_id: int, action: str, csrf: str = Form(...), scope: str = Form(""), period: str = Form(""),
              activity: str = Form(""), day: str = Form(""), time: str = Form(""), days: str = Form(""), direction: str = Form(""),
              student: str = Form(""), change: str = Form(""), count: str = Form(""), category: str = Form(""),
              percent: str = Form(""), item: str = Form(""), to: str = Form(""), who: str = Form(""),
              text: str = Form(""), send: str = Form(""), new_conversation: bool = Form(False)):
    """The form as a chat request: its words are the turn, its choices are the answer the AI would have given."""
    sent = {"scope": scope, "period": period, "activity": activity, "day": day, "time": time, "days": days, "direction": direction,
            "student": student, "change": change, "count": count, "category": category, "percent": percent, "item": item, "to": to,
            "who": who, "text": text, "send": send}
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = _scope(request, sess, course_id, csrf)
    if action not in course_forms.available(professor, course):
        raise HTTPException(404, "The Course Assistant is unavailable for this course.")
    lang = current(request)
    lists, error = _form_lists(professor, course, action)
    if error:
        raise HTTPException(409, i18n.translate(error, lang))
    try:
        answer, words = course_forms.read(action, sent, lists, lang)
    except course_forms.FormError as exc:
        raise HTTPException(422, i18n.translate(str(exc), lang)) from None
    params = {"target": course_id, "prompt": words, "hidden": True, "auto_approve": False, "language": lang,
              "form": {"action": action, "answer": answer}}
    if new_conversation:
        params["new_conversation"] = True
    return _start(professor, course_id, params)


def _start(professor, course_id, params):
    with _start_lock:
        running = jobs.running_for(professor.email, KIND, target=str(course_id))
        if running:  # sent from a second window; the same request twice is only a double click
            return _redirect(course_id, running["id"], busy=(running["params"] or {}).get("prompt") != params["prompt"])
        job_id = jobs.start(KIND, owner=professor.email, params=params,
                            work=lambda job_id: _propose(job_id, professor.id, params))
    return _redirect(course_id, job_id)


def _save_documents(professor_id, uploads):
    """Store a request's files. A file the professor can fix fails inside the request, with its message."""
    if len(uploads) > attachments.MAX_DOCUMENTS:
        raise attachments.FileRefused("Attach up to five files per request.")
    saved = []
    for upload in uploads:
        try:
            saved.append(attachments.save_document(professor_id, upload.filename or "",
                                                   upload.file.read(attachments.MAX_DOCUMENT + 1)))
        finally:
            upload.file.close()
    return saved


def _plan_from_files(request, course_id, prompt, csrf, uploads):
    """A syllabus attached in the chat opens the syllabus planner with its text, ready to review."""
    from musai.web import routes_syllabus

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
        raise HTTPException(403, "Reload Course Assistant and try again.")
    try:
        saved = _save_documents(professor.id, uploads)
        text = "\n\n".join(attachments.document_text(professor.id, document) for document in saved).strip()
    except attachments.FileRefused as exc:
        return routes_syllabus.request_upload(request, professor, course, prompt, error=str(exc))
    if len(text) > syllabus.MAX_TEXT:
        return routes_syllabus.request_upload(request, professor, course, prompt,
                                              error="The syllabus has too much text. Trim it to 48,000 characters.")
    if not text:
        return routes_syllabus.request_upload(
            request, professor, course, prompt,
            error="This file has no readable text. For a scanned PDF, use a text export.")
    return routes_syllabus.request_upload(request, professor, course, prompt, pasted_text=text)


def _propose_content(request, course_id, prompt, csrf, hidden, auto_approve, upload=None, *, documents=(),
                     extra_pictures=False, new_conversation=False):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = _scope(request, sess, course_id, csrf)
        if authoring_enabled(professor, course):
            if not owner_pilot(professor, course):
                hidden = True  # in a real course new content starts hidden; "show" reveals it
            _save_preferences(sess, professor.id, hidden, auto_approve)
        else:
            hidden, auto_approve = True, False
    params = {"target": course_id, "prompt": prompt, "hidden": hidden,
              "auto_approve": auto_approve, "language": current(request)}
    if new_conversation:
        params["new_conversation"] = True
    if upload is not None:
        # A picture the professor can fix fails inside the request, where its message is shown.
        try:
            if extra_pictures:
                raise attachments.PictureRefused("Attach one picture per request.")
            params["picture"] = attachments.save(professor.id, upload.filename or "",
                                                 upload.file.read(attachments.MAX_UPLOAD + 1))
        except attachments.PictureRefused as exc:
            params["picture_error"] = str(exc)
    if documents:
        try:
            params["documents"] = _save_documents(professor.id, list(documents))
        except attachments.FileRefused as exc:
            params["file_error"] = str(exc)
    return _start(professor, course_id, params)


def _message_refused(professor, course, job) -> str:
    """Why the message that goes with a date change can't be scheduled as shown, or "": then nothing is changed."""
    from musai.assistant import course_messages

    dates = (job.get("result") or {}).get("dates") or {}
    if not dates.get("message") or dates.get("applied"):
        return ""
    return course_messages.check(professor, course, job["id"], dates["message"])


@router.post("/{job_id}/dates/apply")
def apply_dates(request: Request, course_id: int, job_id: int, csrf: str = Form(...),
                confirm_sega_schedule: str = Form("")):
    """Confirm the chat's date proposal: save the plan and start the Moodle job (task 23 step 2).

    A proposal that has MUS+AI save to SEGA on its own (`dates.sega_schedule`) needs the card's second,
    distinct confirmation as well (`confirm_sega_schedule=yes`, the owner, December 20, 2026)."""
    from musai.web import routes_dates
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        with course_dates.DECIDING:  # the card as it is now: a newer one, or a cancel, may have retired it meanwhile
            job = _job(professor.email, course.id, job_id)
            if ((job.get("result") or {}).get("dates") or {}).get("sega_schedule") and confirm_sega_schedule != "yes":
                run_id, error = None, course_dates.SEGA_UNCONFIRMED
            else:
                run_id, error = None, _message_refused(professor, course, job)
                if not error:
                    run_id, error = routes_dates.apply_chat_draft(request, sess, professor, course, job)
            if run_id:
                dates = {**job["result"]["dates"], "applied": run_id}
                if dates.get("message"):  # it waits for this date change to finish (`messaging.scheduled.settle`)
                    row = scheduled_messages.add(sess, professor, course, job_id, dates["message"], dates_job=run_id)
                    sess.commit()
                    dates["message"] = {**dates["message"], "scheduled": row.id}
                proposal = {**job["result"]["proposal"],
                            "memo": job["result"]["proposal"]["memo"].replace(
                                "Proposed date changes, not saved:", "Date changes confirmed, Moodle job started:", 1)}
                # The turn's review link would offer the applied edits again; the card links the run instead.
                answer = {key: value for key, value in job["result"]["answer"].items()
                          if key not in ("review_url", "review_label", "applicable")}
                jobs.update(job_id, result={"dates": dates, "proposal": proposal, "answer": answer})
        if run_id:
            progress = routes_dates._editor_job(professor, course, run_id)
    if request.headers.get("HX-Request") != "true":
        target = f"job_id={run_id}" if run_id else f"draft={job_id}"
        return RedirectResponse(f"/courses/{course_id}/cronograma?{target}", status_code=303)
    if run_id:
        return templates.TemplateResponse(request, "content_dates_applied.html",
                                          {"course": course, "job": progress, "chat_job_id": job_id},
                                          headers={"Cache-Control": "no-store"})
    return templates.TemplateResponse(request, "content_dates_refused.html",
                                      {"course": course, "error": error, "job_id": job_id},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/dates/decline")
def decline_dates(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Cancel the chat's date proposal for good: its confirm stops working in every tab and on the Dates page.

    Nothing in the plan or in Moodle changes. Answers with the card as it is now (`GET /{job_id}`), or with the
    same refusal as the confirm when it was already applied or replaced."""
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        _job(professor.email, course.id, job_id)
    error = course_dates.cancel(professor.email, job_id)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/cronograma?draft={job_id}", status_code=303) if error else (
            _redirect(course_id, job_id))
    if error:
        return templates.TemplateResponse(request, "content_dates_refused.html",
                                          {"course": course, "error": error, "job_id": job_id},
                                          headers={"Cache-Control": "no-store"})
    return status(request, course_id, job_id)


@router.post("/{job_id}/mapping/apply")
def apply_mapping(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve the chat's mapping card: save it in MUS+AI, as the review page does (task 23 step 3)."""
    from musai.web import routes_course
    from musai.web.app import templates

    error = ""
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        job = _job(professor.email, course.id, job_id)
        mapping = (job.get("result") or {}).get("mapping") or {}
        try:
            row = routes_course._mapping_proposal(sess, course.id, str(mapping.get("token") or ""))
        except HTTPException:
            row = None
        if mapping.get("saved") or mapping.get("declined") or row is None:
            error = course_mapping.GONE
        else:
            error = routes_course.apply_mapping(sess, professor, course, row)
        if not error:
            course_mapping.settle(job_id, owner=professor.email, token=mapping["token"], saved=True)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/activities?saved=1" if not error else
                                f"/courses/{course_id}", status_code=303)
    return templates.TemplateResponse(request, "content_mapping_result.html",
                                      {"course": course, "error": error, "token": mapping.get("token") or "",
                                       "then": mapping.get("then") or ""},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/weights/apply")
def apply_weights(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve the chat's weights card: saved in MUS+AI as the Weights page saves it (task 23 step 7B)."""
    from musai.assistant import course_weights
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        job = _job(professor.email, course.id, job_id)
        card = (job.get("result") or {}).get("weights") or {}
        if card.get("saved") or not course_weights.check(card, course, professor, job_id):
            error = course_weights.GONE
        else:
            error = course_weights.apply(sess, professor, course, card)
            if not error:
                sess.commit()
        if not error:
            course_weights.settle(job_id, owner=professor.email)
    first = ((card.get("periods") or [{}])[0]).get("key") or ""
    url = f"/courses/{course_id}/weights?period={first}"
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(url if not error else f"/courses/{course_id}", status_code=303)
    return templates.TemplateResponse(request, "content_weights_result.html",
                                      {"course": course, "error": error, "url": url},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/passing/apply")
def apply_passing(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve the chat's passing-grade card: saved as the Overview page saves it."""
    from musai.assistant import course_passing
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        card = (_job(professor.email, course.id, job_id).get("result") or {}).get("passing") or {}
        if card.get("saved") or not course_passing.check(card, course, professor, job_id):
            error = course_passing.GONE
        else:
            error = course_passing.apply(sess, professor, course, card)
            if not error:
                sess.commit()
        if not error:
            course_passing.settle(job_id, owner=professor.email)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/overview" if not error else f"/courses/{course_id}", status_code=303)
    return templates.TemplateResponse(request, "content_passing_result.html",
                                      {"course": course, "error": error, "mark": card.get("after")},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/feedback")
def give_feedback(request: Request, course_id: int, job_id: int, csrf: str = Form(...), vote: str = Form(""), why: str = Form(""),
                  mood: str = Form("")):
    """A thumb, what went wrong, or the short question. Pressing the same thumb again takes it back."""
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    before = _job(professor.email, course.id, job_id)["result"]
    shown = {"vote": before.get("vote") or "", "why": before.get("why") or ""}
    if mood in use_counts.MOODS:
        use_counts.mood(professor.email, mood)
        shown["thanks"] = mood != "dismissed"
    elif vote in ("up", "down"):
        shown = {"vote": "" if vote == shown["vote"] else vote, "why": ""}
        shown["ask_why"] = shown["vote"] == "down"
        shown["thanks"] = shown["vote"] == "up"
    elif why in use_counts.REASONS and shown["vote"] == "down":
        shown.update(why=why, thanks=True)
    if not mood:
        jobs.update(job_id, result={name: shown[name] for name in ("vote", "why")})
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/workspace/content?proposal={job_id}#content-proposal", status_code=303)
    return templates.TemplateResponse(request, "content_feedback.html", {
        "feedback": shown, "assistant_url": f"/courses/{course_id}/content-assistant", "content_job": {"id": job_id}, "csrf": csrf,
    }, headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/student-dates/apply")
def apply_student_dates(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve other dates for one student: a Moodle job starts, and the card follows it."""
    from musai.assistant import course_student_dates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    card = (_job(professor.email, course.id, job_id).get("result") or {}).get("student_dates") or {}
    error = "" if card.get("job") else course_student_dates.start(professor, course, job_id, card)[1]
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/workspace/content?proposal={job_id}#content-proposal", status_code=303)
    return _student_dates_result(request, professor, course, job_id, error)


@router.get("/{job_id}/student-dates/status")
def student_dates_status(request: Request, course_id: int, job_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    return _student_dates_result(request, professor, course, job_id, "")


@router.post("/{job_id}/missing-work/apply")
def apply_missing_work(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve counting a period's missing work as 0 in Moodle, or the way back: a Moodle job starts, and the card follows it."""
    from musai.assistant import course_missing

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    card = (_job(professor.email, course.id, job_id).get("result") or {}).get(course_missing.KIND) or {}
    error = "" if card.get("job") else course_missing.start(professor, course, job_id, card)[1]
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/workspace/content?proposal={job_id}#content-proposal", status_code=303)
    return _missing_work_result(request, professor, course, job_id, error)


@router.get("/{job_id}/missing-work/status")
def missing_work_status(request: Request, course_id: int, job_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
    return _missing_work_result(request, professor, course, job_id, "")


def _missing_work_result(request, professor, course, job_id, error):
    from musai.assistant.course_missing import KIND
    from musai.web.app import templates

    card = (_job(professor.email, course.id, job_id).get("result") or {}).get(KIND) or {}
    run = jobs.get(card["job"], owner=professor.email) if card.get("job") else None
    if not error and (run is None or run["kind"] != KIND):
        raise HTTPException(404, "No such change.")
    return templates.TemplateResponse(request, "content_missing_work_result.html",
                                      {"course": course, "job_id": job_id, "job": run, "error": error, "host": course_host(course)},
                                      headers={"Cache-Control": "no-store"})


def _student_dates_result(request, professor, course, job_id, error):
    from musai.web.app import templates

    card = (_job(professor.email, course.id, job_id).get("result") or {}).get("student_dates") or {}
    run = jobs.get(card["job"], owner=professor.email) if card.get("job") else None
    if not error and (run is None or run["kind"] != "student_dates"):
        raise HTTPException(404, "No such change.")
    places = dict.fromkeys((row["cmid"], row["module"], row["activity"]) for row in card.get("rows") or [])
    return templates.TemplateResponse(request, "content_student_dates_result.html",
                                      {"course": course, "job_id": job_id, "job": run, "error": error,
                                       "host": course_host(course), "places": list(places)},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/message/send")
def send_message(request: Request, course_id: int, job_id: int, csrf: str = Form(...), confirm_send: str = Form("")):
    """Send the chat's message card (task 23 step 7A). The card's Approve only opens the second step, a
    distinct "Send to N students" (`confirm_send=yes`, the owner, December 20, 2026); that one sends it
    live through the Messages page's sender."""
    from musai.assistant import course_messages
    from musai.automation.messaging import MessagingRefused
    from musai.web.app import templates

    error, send_job, confirm = "", None, False
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    job = _job(professor.email, course.id, job_id)
    card = (job.get("result") or {}).get("message") or {}
    error = course_messages.check(professor, course, job_id, card)
    if not error and confirm_send != "yes":
        confirm = True
    elif not error and card.get("when"):  # for later: this confirmation puts it on the schedule
        error, card = course_messages.put_on_schedule(professor, course, job_id)
    elif not error:
        error = course_messages.recheck(professor, course, card, current(request))
        if error:
            # A newer draft may have replaced it during the re-read: show the stored card, with its link
            # (Codex's review, December 21, 2026).
            card = (_job(professor.email, course.id, job_id).get("result") or {}).get("message") or card
    if not error and not confirm and not card.get("scheduled"):
        # Checked again on the stored turn, right before sending: the copy above is from before the re-read.
        try:
            error, send_job, card = course_messages.dispatch(professor, course, job_id, card)
        except MessagingRefused as exc:
            error = str(exc)
    url =f"/courses/{course_id}/mensajes" + (f"#message-{send_job}" if send_job else "")
    # Without JavaScript the same two steps and any refusal render as a page (Codex's review, December 20, 2026).
    page = request.headers.get("HX-Request") != "true"
    return templates.TemplateResponse(request, "content_message_page.html" if page else "content_message_result.html",
                                      {"course": course, "error": error, "url": url, "confirm": confirm,
                                       "card": card, "csrf": csrf, "send_job": send_job,
                                       "assistant_url": f"/courses/{course_id}/content-assistant",
                                       "content_job": {"id": job_id}},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/backup/start")
def start_backup(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve the chat's backup card: the Management page's own backup job starts (task 23 step 8A). A backup
    changes nothing in the course, so this one click is the only confirmation (the owner, December 21, 2026)."""
    from musai.assistant import course_backups
    from musai.web import routes_transfer
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    _job(professor.email, course.id, job_id)  # 404 for a turn that is not this course's

    def begin(offered: dict) -> int:
        professor_id, target = professor.id, course.id
        return jobs.start(jobs.COURSE_BACKUP, owner=professor.email,
                          params={"target": target, "group": course.group_code, "via": "course_assistant",
                                  "moodle": offered},
                          work=lambda backup_job: routes_transfer._backup_work(backup_job, professor_id, target,
                                                                               expect=offered))

    error, backup_job = course_backups.start(professor, course, job_id, begin)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/transfer" if backup_job else f"/courses/{course_id}",
                                status_code=303)
    return templates.TemplateResponse(request, "content_backup_result.html",
                                      {"course": course, "error": error, "backup_job": backup_job},
                                      headers={"Cache-Control": "no-store"})


def _restore_owner(request: Request, course_id: int, job_id: int, csrf: str | None):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if csrf is not None and not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    _job(professor.email, course.id, job_id)  # 404 for a turn that is not this course's
    return professor, course


def _restore_status(request: Request, professor, course, job_id: int, error: str = ""):
    """The restore card after the pick: the check's progress, then what would be deleted and the typed phrase,
    then the restore job's own card; or a refusal, in the professor's language (task 23 step 8B)."""
    from musai import i18n
    from musai.assistant import course_restores
    from musai.web.app import templates

    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course.id}/workspace/content?proposal={job_id}#content-proposal",
                                status_code=303)
    card = (_job(professor.email, course.id, job_id).get("result") or {}).get("restore") or {}
    lang = current(request)
    typed = course_restores.phrase(card, lang) if card.get("group") else ""
    message = i18n.translate(error, lang, phrase=typed, group=course.group_code) if error else ""
    return templates.TemplateResponse(request, "content_restore_status.html", {
        "course": course, "card": card, "state": course_restores.check_state(professor, course, card) if card else
        {"state": "none"}, "error": message, "phrase": typed, "csrf": _csrf(professor.id, course.id),
        "assistant_url": f"/courses/{course.id}/content-assistant", "content_job": {"id": job_id}},
        headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/restore/check")
def check_restore(request: Request, course_id: int, job_id: int, csrf: str = Form(...), file: str = Form("")):
    """The professor picked a backup on the restore card: the Management page's read-only safety check runs on it."""
    from musai.assistant import course_restores
    from musai.web import routes_transfer

    professor, course = _restore_owner(request, course_id, job_id, csrf)

    def begin_check(path: str) -> int:
        professor_id, target = professor.id, course.id
        return jobs.start(jobs.COURSE_RESTORE + ":check", owner=professor.email,
                          params={"target": target, "archive": path, "group": course.group_code,
                                  "via": "course_assistant"},
                          work=lambda check_job: routes_transfer._check_work(check_job, professor_id, target, path))

    error, _ = course_restores.choose(professor, course, job_id, file, begin_check)
    return _restore_status(request, professor, course, job_id, error)


@router.get("/{job_id}/restore/status")
def restore_status(request: Request, course_id: int, job_id: int):
    professor, course = _restore_owner(request, course_id, job_id, None)
    return _restore_status(request, professor, course, job_id)


@router.post("/{job_id}/restore/run")
def run_restore(request: Request, course_id: int, job_id: int, csrf: str = Form(...), phrase: str = Form(""),
                safety: str = Form(""), check_job: str = Form("")):
    """🔴 The live one: after the check, the typed RESTORE {group} starts the restore job, which deletes the
    course's contents and restores the backup (with the safety backup first unless switched off)."""
    from musai.assistant import course_restores
    from musai.web import routes_transfer

    professor, course = _restore_owner(request, course_id, job_id, csrf)

    def begin_restore(path: str, check_job: int, keep_safety: bool, force: bool, offered: dict) -> int:
        professor_id, target = professor.id, course.id
        return jobs.start(jobs.COURSE_RESTORE, owner=professor.email,
                          params={"target": target, "group": course.group_code, "archive": path,
                                  "via": "course_assistant", "safety_backup": keep_safety, "moodle": offered},
                          work=lambda restore_job: course_restores.work(
                              restore_job, professor_id, target, path, check_job, safety=keep_safety, force=force,
                              restore_work=routes_transfer._restore_work, expect=offered), writes=target)

    error, _ = course_restores.restore(professor, course, job_id, phrase, safety == "yes", begin_restore, check_job)
    return _restore_status(request, professor, course, job_id, error)


@router.post("/{job_id}/partials/apply")
def apply_partials(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve the chat's partials card: saved in MUS+AI through the partial page's functions (task 23 step 5)."""
    from musai.assistant import course_partials
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        job = _job(professor.email, course.id, job_id)
        card = (job.get("result") or {}).get("partials") or {}
        if card.get("saved") or not course_partials.check(card, course, professor, job_id):
            error = course_partials.GONE
        else:
            error = course_partials.apply(sess, professor, course, card)
            if not error:
                sess.commit()
        if not error:
            course_partials.settle(job_id, owner=professor.email)
    url = f"/courses/{course_id}/partial/{card.get('period')}"
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(url if not error else f"/courses/{course_id}", status_code=303)
    return templates.TemplateResponse(request, "content_partials_result.html",
                                      {"course": course, "error": error, "url": url},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/sega/check")
def start_sega_check(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """The SEGA card's button: the read-only SEGA dry run with the professor's own login (task 23 step 5B-1)."""
    from musai import i18n
    from musai.assistant import course_sega

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    job = _job(professor.email, course.id, job_id)
    card = (job.get("result") or {}).get("sega") or {}
    if card.get("check"):
        return _sega_check(request, course, job_id, card, professor)
    if not course_sega.check(card, course, professor, job_id):
        raise HTTPException(409, i18n.translate(course_sega.GONE, current(request)))
    check_id, refusal, params = course_sega.start_check(professor, course, job_id, card)
    if check_id is None:
        raise HTTPException(409, i18n.translate(refusal, current(request), **params))
    card = {**card, "check": check_id}
    jobs.update(job_id, result={"sega": card})
    return _sega_check(request, course, job_id, card, professor)


@router.get("/{job_id}/sega/check/{check_id}")
def sega_check_status(request: Request, course_id: int, job_id: int, check_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
    card = (_job(professor.email, course.id, job_id).get("result") or {}).get("sega") or {}
    if card.get("check") != check_id:
        raise HTTPException(404, "No such SEGA check.")
    return _sega_check(request, course, job_id, card, professor)


def _sega_check(request, course, job_id, card, professor):
    """The check's fragment; under a check that found no conflict, the save form (task 23 step 5B-2)."""
    from musai.assistant import course_sega
    from musai.web.app import templates

    check = jobs.get(card["check"], owner=professor.email)
    if check is None or check["kind"] != course_sega.CHECK_KIND:
        raise HTTPException(404, "No such SEGA check.")
    form = course_sega.save_form(card, check, current(request))
    return templates.TemplateResponse(request, "content_sega_check.html",
                                      {"course": course, "job_id": job_id, "check": check, "save_form": form,
                                       "csrf": _csrf(professor.id, course.id)},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/sega/save")
def start_sega_save(request: Request, course_id: int, job_id: int, csrf: str = Form(...),
                    confirm_sega: str = Form(""), date: str = Form("")):
    """The second confirmation (task 23 step 5B-2): the typed phrase starts one save, Guardar only."""
    from musai import i18n
    from musai.assistant import course_sega

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
    lang = current(request)
    job = _job(professor.email, course.id, job_id)
    result = job.get("result") or {}
    card = result.get("sega") or {}
    if card.get("save"):
        return _sega_save(request, course, job_id, card["save"], professor.email)
    if not course_sega.check(card, course, professor, job_id):
        raise HTTPException(409, i18n.translate(course_sega.GONE, lang))
    save_id, refusal, params = course_sega.start_save(professor, course, job_id, card, typed=confirm_sega,
                                                      shown_date=date, lang=lang)
    if save_id is None:
        raise HTTPException(409, i18n.translate(refusal, lang, **params))
    update = {"sega": {**card, "save": save_id}}
    if result.get("proposal"):
        update["proposal"] = {**result["proposal"], "memo": str(result["proposal"].get("memo") or "").replace(
            "Reviewed", "Started a SEGA save (Guardar only) after reviewing", 1).replace(", nothing sent", "", 1)}
    jobs.update(job_id, result=update)
    return _sega_save(request, course, job_id, save_id, professor.email)


@router.get("/{job_id}/sega/save/{save_id}")
def sega_save_status(request: Request, course_id: int, job_id: int, save_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
    card = (_job(professor.email, course.id, job_id).get("result") or {}).get("sega") or {}
    if card.get("save") != save_id:
        raise HTTPException(404, "No such SEGA save.")
    return _sega_save(request, course, job_id, save_id, professor.email)


def _sega_save(request, course, job_id, save_id, owner):
    from musai.assistant import course_sega
    from musai.web.app import templates

    save = jobs.get(save_id, owner=owner)
    if save is None or save["kind"] != course_sega.SAVE_KIND:
        raise HTTPException(404, "No such SEGA save.")
    cut_off = save["running"] and (save["stale"] or jobs.interrupted(save))
    return templates.TemplateResponse(request, "content_sega_save.html",
                                      {"course": course, "job_id": job_id, "save": save, "cut_off": cut_off},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/grading/apply")
def apply_grading(request: Request, course_id: int, job_id: int, csrf: str = Form(...),
                  confirm_grading: str = Form("")):
    """The card's second confirmation: the Grades page's live run for the activities the preview drafted."""
    from musai import i18n
    from musai.assistant import course_grading
    from musai.grading import drafts as grading_drafts, queue
    from musai.web import routes_grader

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        job = _job(professor.email, course.id, job_id)
        card = (job.get("result") or {}).get("grading") or {}
        lang = current(request)
        if confirm_grading != "save":
            raise HTTPException(409, i18n.translate(course_grading.CONFIRM, lang))
        if card.get("applied") or not course_grading.check(card, course, professor, job_id):
            raise HTTPException(409, i18n.translate(course_grading.GONE, lang))
        current_rows = {row["activity"].id: row for row in queue.rows(sess, course.id)}
        targets = {int(k): tuple(v) for k, v in card["targets"].items()}
        for activity_id, target in targets.items():
            row = current_rows.get(activity_id)
            if row is None or target != (row["action"], row["activity"].moodle_cmid, row["activity"].moodle_modname):
                raise HTTPException(409, i18n.translate(course_grading.CHANGED, lang))
        preview = jobs.get(card.get("preview") or 0, owner=professor.email)
        if preview and grading_drafts.edited(preview):
            raise HTTPException(409, i18n.translate(grading_drafts.EDITED, lang))  # this card shows the marks before that
        approved = routes_grader.approved_marks(professor, course, targets, card.get("preview") or 0)
        if approved is None:
            raise HTTPException(409, i18n.translate(course_grading.GONE, lang))
        run = routes_grader.start_from_chat(professor, course, targets, card.get("student") or "", apply=True,
                                            approved=approved)
        if run is None:
            raise HTTPException(409, i18n.translate(course_grading.BUSY, lang))
        result = job["result"]
        proposal = {**result["proposal"], "memo": result["proposal"]["memo"].replace(
            "Previewed grading, nothing saved:", "Grading confirmed, saving the marks in Moodle:", 1)}
        jobs.update(job_id, result={"grading": {**card, "applied": run}, "proposal": proposal})
        jobs.update(card["preview"], result={"applied": run})
    url = f"/courses/{course_id}/grader?job_id={run}"
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(url, status_code=303)
    from musai.web.app import templates

    return templates.TemplateResponse(request, "content_grading_started.html", {"course": course, "run": run},
                                      headers={"Cache-Control": "no-store"})


@router.post("/{job_id}/gradebook/apply")
def apply_gradebook(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Approve the chat's Gradebook card: save it in MUS+AI, as the Gradebook's review page does."""
    from musai import i18n
    from musai.grading import gradebook_changes
    from musai.models import GradebookProposal
    from musai.web.app import templates
    from musai.web.routes_gradebook import TTL

    error = ""
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Course Assistant and try again.")
        job = _job(professor.email, course.id, job_id)
        card = (job.get("result") or {}).get("gradebook") or {}
        token = str(card.get("token") or "")
        gradebook_changes.lock_course(sess, course)
        row = sess.get(GradebookProposal, token) if len(token) == 32 else None
        if (card.get("saved") or card.get("declined") or row is None or row.course_id != course.id
                or "plan" not in row.payload or row.created_at < datetime.utcnow() - TTL):
            error = course_gradebook.GONE
        else:
            refused = course_gradebook.apply_proposal(sess, professor, course, row)
            if refused is not None:
                limit = refused.args[1] if len(refused.args) > 1 else 100
                error = i18n.translate(refused.args[0], current(request), limit=limit)
        if not error:
            course_gradebook.settle(job_id, owner=professor.email, token=token, saved=True)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/courses/{course_id}/grades?view=detailed&saved=gradebook" if not error else
                                f"/courses/{course_id}", status_code=303)
    return templates.TemplateResponse(request, "content_gradebook_result.html",
                                      {"course": course, "error": error, "token": token},
                                      headers={"Cache-Control": "no-store"})


@router.get("/history")
def earlier_turns(request: Request, course_id: int, before: int | None = Query(None, ge=1)):
    """Older turns of this professor in this course, oldest first, for "Earlier messages".

    Read-only. Without `before` it starts from the newest turn. The next cursor rides on the
    fragment's root (`data-history-before`) and in the `X-MUSAI-History-Before` header, empty at
    the start of the history. `before` is optional so the ownership check always runs first
    (`test_route_scoping`). Declared before `/{job_id}`, which would otherwise claim the path.
    """
    from musai.web.app import templates

    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id)
        values = context(sess, professor, course)
        turns, cursor = content_history.history(sess, owner=professor.email, course_id=course_id,
                                                before=before)
    content_history.mark_attachments(professor.id, turns)
    return templates.TemplateResponse(request, "content_history.html", {
        "request": request, "course": course, "turns": turns, "history_before": cursor, **values,
    }, headers={"Cache-Control": "private, no-store", "X-MUSAI-History-Before": str(cursor or "")})


@router.get("/{job_id}")
def status(request: Request, course_id: int, job_id: int):
    from musai.web.app import templates

    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id)
        values = context(sess, professor, course)
        job = _job(professor.email, course_id, job_id)
    return templates.TemplateResponse(request, "content_assistant_status.html", {
        "request": request, "course": course, "content_job": job, **values,
    })


@router.get("/{job_id}/picture")
def attached_picture(request: Request, course_id: int, job_id: int):
    """The cleaned picture attached to one of this professor's requests, for its proposal card."""
    with Session(engine) as sess:
        professor, _course = _scope(request, sess, course_id)
        picture = _job(professor.email, course_id, job_id)["params"].get("picture")
    try:
        blob = attachments.load(professor.id, picture or {})
    except attachments.PictureRefused:
        raise HTTPException(404, "This request has no picture.") from None
    return Response(blob, media_type=picture["mime"], headers={"Cache-Control": "private, max-age=3600"})


@router.get("/{job_id}/files/{number}")
def attached_file(request: Request, course_id: int, job_id: int, number: int):
    """One of the files attached to this professor's request, as they sent it."""
    with Session(engine) as sess:
        professor, _course = _scope(request, sess, course_id)
        documents = _job(professor.email, course_id, job_id)["params"].get("documents") or []
    if not 1 <= number <= len(documents):
        raise HTTPException(404, "This request has no such file.")
    document = documents[number - 1]
    try:
        blob = attachments.load_document(professor.id, document)
    except attachments.FileRefused:
        raise HTTPException(404, "This request has no such file.") from None
    return Response(blob, media_type=document["mime"], headers={
        "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(document['name'])}"})


@router.get("/{job_id}/activity-backup")
def download_activity_backup(request: Request, course_id: int, job_id: int):
    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id, authoring=True)
        result = _backup_result(_job(professor.email, course_id, job_id))
        path = activity_backup.archive_path(professor.id, course_id, job_id)
    if not result or not path.is_file():
        raise HTTPException(404, "This activity backup is unavailable.")
    with path.open("rb") as archive:
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
    if digest != result["sha256"]:
        raise HTTPException(404, "This activity backup did not pass verification.")
    return FileResponse(path, filename=result["filename"], media_type="application/octet-stream",
                        headers={"Cache-Control": "private, no-store"})


def _restore_review(job):
    result = job["result"]
    actions = result.get("proposal", {}).get("actions", [])
    if job["status"] != "done" or result.get("decision") or [a["kind"] for a in actions] != ["restore_activity"]:
        raise HTTPException(409, "Open a pending quiz restore proposal.")
    return result


def _save_restore_review(sess, saved_json, job_id, result, **fields):
    changed = sess.execute(update(JobRequest).where(
        JobRequest.id == job_id, JobRequest.status == "done", JobRequest.result_json == saved_json,
    ).values(result_json=json.dumps(result), **fields))
    sess.commit()
    return changed.rowcount == 1


@router.post("/{job_id}/restore-file")
def restore_file(request: Request, course_id: int, job_id: int, csrf: str = Form(...),
                 archive: UploadFile | None = File(None)):
    with Session(engine) as sess:
        professor, _ = _scope(request, sess, course_id, csrf, authoring=True)
        saved = sess.get(JobRequest, job_id)
        result = _restore_review(_job(professor.email, course_id, job_id))
        saved_json = saved.result_json
        professor_id = professor.id
    token = token_hex(16)
    path = activity_restore.upload_path(professor_id, course_id, token)
    previous = result.get("restore_file")
    try:
        content_moodle.require(archive and archive.filename, activity_restore.UPLOAD_MESSAGES["extension"])
        filename = (archive.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        content_moodle.require(filename.lower().endswith(".mbz"), activity_restore.UPLOAD_MESSAGES["extension"])
        metadata = activity_restore.stage_upload(archive.file, path)
        result["restore_file"] = {**metadata, "token": token, "filename": filename[:255]}
        result["restore_error"] = None
    except (MoodleSourceError, OSError) as exc:
        result["restore_error"] = str(exc) if isinstance(exc, MoodleSourceError) else "The file could not be saved."
        result["restore_file"] = None
    with Session(engine) as sess:
        saved = _save_restore_review(sess, saved_json, job_id, result)
    if not saved:
        path.unlink(missing_ok=True)
    elif previous:
        activity_restore.upload_path(professor_id, course_id, previous["token"]).unlink(missing_ok=True)
    return _redirect(course_id, job_id)


@router.post("/{job_id}/restore-confirm")
def restore_confirm(request: Request, course_id: int, job_id: int, csrf: str = Form(...),
                    token: str = Form(...)):
    with _start_lock, Session(engine) as sess:
        professor, course = _scope(request, sess, course_id, csrf, authoring=True)
        saved = sess.get(JobRequest, job_id)
        job = _job(professor.email, course_id, job_id)
        if job["result"].get("decision"):
            return _redirect(course_id, job_id)
        result = _restore_review(job)
        metadata = result.get("restore_file")
        if not metadata or token != metadata["token"]:
            raise HTTPException(409, "Preview this backup before restoring it.")
        path = activity_restore.upload_path(professor.id, course_id, token)
        try:
            expired = path.stat().st_mtime < time() - activity_restore.UPLOAD_TTL
        except FileNotFoundError:
            expired = True
        if expired:
            result.update(restore_file=None, restore_error=activity_restore.UPLOAD_MESSAGES["expired"])
            _save_restore_review(sess, saved.result_json, job_id, result)
            return _redirect(course_id, job_id)
        try:
            _require_review_target(course, result)
        except content_agent.ReviewError as exc:
            raise HTTPException(409, str(exc)) from exc
        running = jobs.running_for(professor.email, KIND, target=str(course_id))
        if running:
            return _redirect(course_id, running["id"])
        if jobs.course_busy(course_id):
            raise HTTPException(409, jobs.COURSE_BUSY)
        professor_id, owner = professor.id, professor.email
        result.update(decision="approve", steps=[], check_moodle=False)
        if _save_restore_review(sess, saved.result_json, job_id, result,
                                status="pending", created_at=datetime.utcnow(), finished_at=None):
            jobs.launch(job_id, "activity_restore", owner=owner, params=job["params"],
                        work=lambda _: _apply_restore(job_id, professor_id, course_id, result, path),
                        writes=course_id)
    return _redirect(course_id, job_id)


@router.post("/{job_id}/review")
def review(request: Request, course_id: int, job_id: int, csrf: str = Form(...),
           decision: str = Form(...), phrase: str = Form(""), safety: str = Form("")):
    if decision not in ("approve", "decline", "confirm_remove", "continue"):
        raise HTTPException(422, "Choose whether to apply this proposal.")
    with _start_lock, Session(engine, expire_on_commit=False) as sess:
        professor, course = _scope(request, sess, course_id, csrf)
        saved = sess.get(JobRequest, job_id)
        job = _job(professor.email, course_id, job_id)
        result = job["result"]
        if any(a["kind"] == "restore_activity" for a in result.get("proposal", {}).get("actions", [])):
            raise HTTPException(409, "Preview the backup and use Restore quiz to confirm.")
        continuing = decision == "continue"
        if continuing and not job["can_continue"]:
            return _redirect(course_id, job_id)
        if not continuing and (job["status"] != "done" or not result.get("proposal", {}).get("actions")
                               or result.get("decision")):
            return _redirect(course_id, job_id)
        removing = any(a["kind"] in content_agent.REMOVALS for a in result["proposal"]["actions"])
        if decision in ("approve", "confirm_remove") and result["proposal"]["actions"][0]["kind"] == "remove_many":
            # Many things at once: the typed phrase, which names the course, stands for both confirmations.
            if not content_agent.typed_delete(phrase, course.group_code):
                wanted = content_agent.delete_phrases(course.group_code)[current(request) == "es"]
                raise HTTPException(422, i18n.translate("Type {phrase} exactly to delete.", current(request),
                                                        phrase=wanted))
            decision = "confirm_remove"
            result.update(removal_reviewed=True, safety=safety == "yes")
        first_removal_review = removing and decision == "approve"
        if first_removal_review and result.get("removal_reviewed"):
            return _redirect(course_id, job_id)
        if decision == "confirm_remove" and not (removing and result.get("removal_reviewed")):
            raise HTTPException(409, "Review the removal proposal before confirming it.")
        applying = continuing or decision == "confirm_remove" or (decision == "approve" and not removing)
        if applying:
            running = jobs.running_for(professor.email, KIND, target=str(course_id))
            if running and not (continuing and running["id"] == job_id and job["interrupted"]):
                return _redirect(course_id, running["id"])
            if jobs.course_busy(course_id, but=job_id):
                raise HTTPException(409, jobs.COURSE_BUSY)
            with _pausing_lock:
                _pausing.discard(job_id)
        if first_removal_review:
            result["removal_reviewed"] = True
        elif not continuing:
            result["decision"] = "approve" if applying else "decline"
            result["steps"] = []
        if applying:
            result["ok"] = False
            result["error"] = None
            result["paused"] = False
            if not continuing:
                result["removal_confirmed"] = decision == "confirm_remove"
        changes = {"result_json": json.dumps(result)}
        if applying:
            changes.update(status="pending", created_at=datetime.utcnow(), finished_at=None)
        claim = sess.execute(update(JobRequest).where(
            JobRequest.id == job_id, JobRequest.status == job["status"],
            JobRequest.result_json == saved.result_json,
        ).values(**changes))
        if claim.rowcount != 1:
            return _redirect(course_id, job_id)
        sess.commit()
        trace(job_id, "review_decided", course_id=course_id, decision=decision)
        if applying:
            jobs.launch(job_id, "content_apply", owner=professor.email, params=job["params"],
                        work=lambda _: _apply(job_id, professor.id, course.id, result, continuing=continuing),
                        writes=course.id)
    return _redirect(course_id, job_id)


@router.post("/{job_id}/pause")
def pause(request: Request, course_id: int, job_id: int, csrf: str = Form(...)):
    """Stop a batch build after its current step. Continue picks it up from the checkpoint."""
    with Session(engine, expire_on_commit=False) as sess:
        professor, _ = _scope(request, sess, course_id, csrf)
    job = _job(professor.email, course_id, job_id)
    if not job["can_pause"]:
        return _redirect(course_id, job_id)
    with _pausing_lock:
        _pausing.add(job_id)
    trace(job_id, "pause_requested", course_id=course_id, message="Pausing after the current step…")
    return _redirect(course_id, job_id)


def _target(professor_id, course_id):
    with Session(engine, expire_on_commit=False) as sess:
        professor = sess.get(Professor, professor_id)
        course = owns(sess, professor_id, course_id)
        if not professor or not course or not enabled(professor, course):
            raise content_agent.ReviewError("The selected Moodle course is unavailable.")
        return professor, course


def _said(actor, course, job_id, params, files) -> tuple[list[dict], str]:
    """The conversation Gemini remembers, and the professor's own words in it with the text of their files."""
    fresh = params.get("new_conversation")
    return ([] if fresh else content_history.memory(actor, course.id, job_id),
            "\n".join([params["prompt"], *([] if fresh else content_history.said(actor, course.id, job_id)),
                       *(entry.get("text") or "" for entry in files or [])]))


def _asked(job_id, course, actor, **request):
    """One Gemini request of a proposal, traced and paid for."""
    started = monotonic()
    result = gemini.generate(**request)
    trace(job_id, "gemini_finished", model=result.model, ok=result.ok, reason=result.reason, profile=request["profile"].name,
          calls=result.calls, tokens_in=result.tokens_in, tokens_out=result.tokens_out,
          elapsed_ms=round((monotonic() - started) * 1000))
    if result.calls:
        with Session(engine) as sess:
            budget.record(sess, actor, result)
            sess.commit()
        metering.record_safely(actor, "content_proposal", detail=str(course.id), requests=result.calls,
                               tokens_in=result.tokens_in, tokens_out=result.tokens_out, model=result.model)
    if not result.ok:
        if result.reason in refusals.SHORT:
            raise AiStopped(result.reason)
        raise content_agent.ReviewError(refusals.explain(
            result.reason, "Gemini could not prepare a proposal. Try again in a moment."))
    return result


def _label_edits(job_id, course, actor, params, proposal, live, files) -> None:
    """The new text of every label the plan changes: its text is read in Moodle, and Gemini answers with edits on it.
    A label the request doesn't change after all leaves the plan. A doubt about one is a question, with nothing to approve."""
    labels = [action for action in proposal.actions if action.kind == "edit_label"]
    if not labels:
        return
    if len(labels) > label_text.MOST_LABELS:
        raise content_agent.ReviewError(label_text.TOO_MANY)
    conversation, said = _said(actor, course, job_id, params, files)
    same = []
    for action in labels:
        label = action.affected[0]
        trace(job_id, "label_read", label_id=label["id"], message="Reading the label's text…")
        html = label_text.read(live(), label["id"])
        contents = label_text.contents(html, name=label["name"], tab=label["tab"], prompt=params["prompt"],
                                       conversation=conversation, language=params["language"])
        for attempt in (1, 2):
            with Session(engine) as sess:
                allowed, reason = budget.check(sess, actor, is_admin=access.is_owner(actor))
                sess.commit()
            if not allowed:
                raise AiStopped(reason)
            answer = _asked(job_id, course, actor, system=label_text.SYSTEM, profile=label_text.PROFILE,
                            response_schema=label_text.SCHEMA, contents=contents)
            try:
                action.edits, action.changes, unclear = label_text.answered(answer.text, html, said)
                break
            except content_agent.InvalidProposal as exc:
                if attempt == 2:
                    raise
                trace(job_id, "proposal_validation_retry", validation_issues=exc.issues)
                contents = json.dumps({**json.loads(contents), "validation_feedback": exc.issues}, ensure_ascii=False)
        action.version = label_text.version(html)
        if unclear:
            proposal.actions, proposal.notes, proposal.message = [], [], unclear
            return
        if not action.edits:
            same.append(action)
    proposal.actions = [action for action in proposal.actions if action not in same]
    if not proposal.actions:
        raise content_agent.ReviewError(label_text.SAME)
    proposal.notes += [line for action in proposal.actions for line in label_text.lines(action)]


def _generate_review(job_id, course, actor, params, snapshot, *, allow_authoring, activity_branches=(),
                     documents=(), files=None):
    pilot = allow_authoring and snapshot.get("introduction_authoring", False)
    profile = content_agent.PILOT_PROFILE if pilot else content_agent.PROFILE
    conversation, said = _said(actor, course, job_id, params, files)
    contents = content_agent.context(snapshot, subject=course.subject, hidden=params["hidden"],
                                     language=params["language"], prompt=params["prompt"],
                                     course_name=f"{course.subject} · {course.moodle_fullname or course.group_code}",
                                     moodle_space=course_host(course), allow_authoring=allow_authoring,
                                     picture=params.get("picture"), files=files, conversation=conversation)
    system, schema = content_agent.SYSTEM, content_agent.SCHEMA
    if pilot:
        request = json.loads(contents)
        request["activity_index"] = activity_catalog.index()
        if activity_branches:
            system, schema = content_agent.activity_prompt(activity_branches)
            for key in ("activities_for_backup", "quizzes", "formats_available", "pilot_tab"):
                request.pop(key, None)
        contents = json.dumps(request, ensure_ascii=False)
    if documents:
        system, schema = content_agent.with_files(system, schema)
    for attempt in (1, 2):
        result = _asked(job_id, course, actor, system=system, profile=profile, response_schema=schema, contents=contents)
        try:
            proposal = content_agent.validated(result.text, snapshot, hidden=params["hidden"],
                                               allow_authoring=allow_authoring, activity_branches=activity_branches,
                                               picture=params.get("picture"), documents=list(documents))
            if any(action.external_url and action.external_url not in params["prompt"] for action in proposal.actions):
                raise content_agent.ReviewError("Include the exact HTTPS URL to add as a Moodle resource.")
            content_agent.check_links(proposal, said)
            return proposal
        except content_agent.InvalidProposal as exc:
            if attempt == 2:
                raise
            with Session(engine) as sess:
                allowed, _ = budget.check(sess, actor, is_admin=access.is_owner(actor))
                sess.commit()
            if not allowed:
                raise
            trace(job_id, "proposal_validation_retry", validation_issues=exc.issues)
            request = json.loads(contents)
            request["validation_feedback"] = exc.issues
            contents = json.dumps(request, ensure_ascii=False)


def _conversation_files(professor, course, job_id, params):
    """The files Gemini reads: this request's, then those attached earlier in this conversation.

    A follow-up such as "now make a quiz from it" needs the file sent two turns ago. Earlier files
    whose stored copy is gone are left out; at most MAX_DOCUMENTS, newest first.
    """
    current = list(params.get("documents") or [])
    earlier = [] if params.get("new_conversation") else content_history.documents(professor.email, course.id, job_id)
    seen = {document["sha256"] for document in current}
    kept = []
    for document in earlier:
        if document["sha256"] in seen or len(current) + len(kept) >= attachments.MAX_DOCUMENTS:
            continue
        try:
            attachments.document_text(professor.id, document)
        except attachments.FileRefused:
            continue
        seen.add(document["sha256"])
        kept.append(document)
    documents = current + kept
    if not documents:
        return [], None
    try:
        return documents, attachments.documents_for_prompt(professor.id, documents, earlier=len(kept))
    except attachments.FileRefused as exc:
        raise content_agent.ReviewError(str(exc)) from None


def _routed(job_id, actor, prompt, memory):
    """Question or change, by the quick router. Booked and traced; a failure means "change"."""
    started = monotonic()
    kind, result = course_reader.route(prompt, previous=memory[-1] if memory else None)
    if result.calls:
        with Session(engine) as sess:
            budget.record(sess, actor, result)
            sess.commit()
        metering.record_safely(actor, "assistant_router", requests=result.calls, tokens_in=result.tokens_in,
                               tokens_out=result.tokens_out, model=result.model)
    trace(job_id, "request_routed", route=kind, ok=result.ok, reason=result.reason, tokens_in=result.tokens_in,
          tokens_out=result.tokens_out, elapsed_ms=round((monotonic() - started) * 1000))
    if not result.ok and refusals.explain(result.reason, ""):
        raise AiStopped(result.reason)  # every later call would be refused too, after opening Moodle
    return kind


def _contents(professor, course):
    """`(what the course has, how many seconds ago it was read)`, from the copy when it is fresh."""
    snapshot_key = _snapshot_key(professor, course)
    cached = content_snapshots.get(snapshot_key)
    if cached:
        return cached["snapshot"], cached.get("age_s", 0)
    snapshot, chooser = _read_course(professor, course)
    content_snapshots.put(snapshot_key, snapshot, chooser)
    return snapshot, 0


def _answer(job_id, professor, course, params, memory, files):
    """A question: read-only tools, an answer turn in the chat, nothing written anywhere."""
    started = monotonic()
    trace(job_id, "answer_started", course_id=course.id, result={"route": course_reader.QUESTION},
          message="Looking it up…")
    lang = params.get("language") or "en"

    def ask():
        return course_reader.answer(professor=professor, course=course, prompt=params["prompt"], lang=lang,
                                    conversation=memory, files=files, load_contents=lambda: _contents(professor, course))

    result = ask()
    if result.get("unread"):  # it needed students or grades, and this Gradebook was never read: read it, then ask once more
        read = _gradebook_refresh(job_id, professor, course, lang)
        if read.get("refreshed"):
            result, count = ask(), read["now_enrolled"]
            note = i18n.translate("MUS+AI had not read this group's Gradebook yet, so it just did. Students: {count}.", lang, count=count)
        else:
            note = read["answer"]["text"]
        if result["ok"]:
            result["answer"]["text"] = f"{note}\n\n{result['answer']['text']}" if read.get("refreshed") else (
                f"{result['answer']['text']}\n\n{note}")
    trace(job_id, "answer_finished", ok=result["ok"], tools=(result.get("answer") or result).get("tools", []),
          sources=[source["id"] for source in (result.get("answer") or {}).get("sources", [])],
          elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _by_form(job_id, professor, course, params):
    """A request made with one of the chat's forms: the same card as in words, with no AI in between (`course_forms`)."""
    action, answer = params["form"]["action"], params["form"]["answer"]
    trace(job_id, "form_sent", course_id=course.id, action=action, message="Reading the course…")
    if action == course_forms.DATES:
        return _dates(job_id, professor, course, params, [], given=answer)
    if action == course_forms.STUDENT:
        return _student_dates(job_id, professor, course, params, [], given=answer)
    if action == course_forms.PARTIAL:
        return _partials(job_id, professor, course, params, [], given=answer)
    if action == course_forms.WEIGHTS:
        return _weights(job_id, professor, course, params, [], given=answer)
    if action == course_forms.MESSAGE:
        return _message(job_id, professor, course, params, [], given=answer)
    if action == course_forms.BACKUP:
        return _backup(job_id, professor, course, params)
    if action == course_forms.GRADEBOOK:
        return {**_gradebook_refresh(job_id, professor, course, params.get("language") or "en"), "route": course_reader.GRADEBOOK}
    snapshot, _age = _contents(professor, course)
    proposal = content_agent.validated(json.dumps(answer), snapshot, hidden=True, allow_authoring=authoring_enabled(professor, course))
    return {"ok": True, "proposal": proposal.model_dump(mode="json"), "hidden": True, "before": content_agent.fingerprint(snapshot),
            "moodle_id": str(course.moodle_course_id), "course_settings": content_agent.settings_fingerprint(snapshot),
            "moodle_host": course_host(course), "settings_version": None, "current_format": snapshot["format"],
            "section_zero_above_tabs": snapshot.get("section_zero_above_tabs"), "picture": None}


def _dates(job_id, professor, course, params, memory, *, handed=False, given=None):
    """A date change: the plan's new windows in the chat, applied on the Dates page. Nothing is written."""
    started = monotonic()
    trace(job_id, "dates_started", course_id=course.id, result={"route": course_reader.DATES},
          message="Working out the new dates…")
    # With no saved plan, the turn first reads each activity's dates from Moodle (`coursedates.current`).
    result = course_dates.propose(professor=professor, course=course, prompt=params["prompt"],
                                  lang=params.get("language") or "en", conversation=memory,
                                  review_url=f"/courses/{course.id}/cronograma?draft={job_id}",
                                  on_step=lambda message: trace(job_id, "dates_read", message=message),
                                  chat_job=job_id, given=given)
    if result.get("some_students"):  # read as the group's, but it names only some students
        return _student_dates(job_id, professor, course, params, memory, handed=True)
    if (result.get("dates") or {}).get("touches"):  # a new card: the ones waiting about the same dates stop here
        course_dates.replace_older(professor.email, course.id, job_id, result["dates"]["touches"])
    trace(job_id, "dates_finished", ok=result["ok"], periods=(result.get("dates") or {}).get("periods", []),
          writable=(result.get("dates") or {}).get("writable"), elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _student_dates(job_id, professor, course, params, memory, *, handed=False, given=None):
    """Other dates, time or attempts for one student: a card, written in Moodle on Approve."""
    from musai.assistant import course_student_dates

    started = monotonic()
    trace(job_id, "student_dates_started", course_id=course.id, result={"route": "student_dates"},
          message="Reading the course…")
    result = course_student_dates.propose(
        professor=professor, course=course, prompt=params["prompt"], lang=params.get("language") or "en", conversation=memory,
        chat_job=job_id, given=given, load_contents=lambda: _contents(professor, course),
        on_step=lambda message: trace(job_id, "student_dates_read", message=message))
    if result.get("everyone"):
        if not handed:
            return _dates(job_id, professor, course, params, memory)
        raise content_agent.ReviewError("Say whether it is for the whole group or for one student, by name.")
    trace(job_id, "student_dates_finished", ok=result["ok"], rows=len((result.get("student_dates") or {}).get("rows") or []),
          elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _mapping(job_id, professor, course, params, memory):
    """Where activities count: a from → to card in the chat; Approve saves it in MUS+AI only."""
    started = monotonic()
    trace(job_id, "mapping_started", course_id=course.id, result={"route": course_reader.MAPPING},
          message="Checking where activities count…")
    result = course_mapping.propose(professor=professor, course=course, prompt=params["prompt"],
                                    lang=params.get("language") or "en", conversation=memory, chat_job=job_id,
                                    on_step=lambda message: trace(job_id, "mapping_read", message=message))
    trace(job_id, "mapping_finished", ok=result["ok"], changes=(result.get("mapping") or {}).get("count", 0),
          elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _partials(job_id, professor, course, params, memory, *, given=None):
    """Partials: compute, curve, grades by hand and extra credit, as a card saved in MUS+AI on Approve."""
    from musai.assistant import course_partials

    started = monotonic()
    trace(job_id, "partials_started", course_id=course.id, result={"route": "partials"},
          message="Reading the partial grades…")
    result = course_partials.propose(professor=professor, course=course, prompt=params["prompt"],
                                     lang=params.get("language") or "en", conversation=memory, chat_job=job_id, given=given,
                                     on_step=lambda message: trace(job_id, "partials_read", message=message))
    card = result.get("partials") or {}
    trace(job_id, "partials_finished", ok=result["ok"], intent=card.get("intent"), changes=len(card.get("changes") or []),
          elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _weights(job_id, professor, course, params, memory, *, given=None):
    """Weights: category percentages per period, as a card saved in MUS+AI on Approve (task 23 step 7B)."""
    from musai.assistant import course_weights

    started = monotonic()
    trace(job_id, "weights_started", course_id=course.id, result={"route": "weights"},
          message="Reading the category weights…")
    result = course_weights.propose(professor=professor, course=course, prompt=params["prompt"],
                                    lang=params.get("language") or "en", conversation=memory, chat_job=job_id, given=given)
    card = result.get("weights") or {}
    trace(job_id, "weights_finished", ok=result["ok"], periods=len(card.get("periods") or []),
          elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _passing(job_id, professor, course, params):
    """What the course is passed with, as a card saved in MUS+AI on Approve. Read without another AI call."""
    from musai.assistant import course_passing

    trace(job_id, "passing_started", course_id=course.id, result={"route": "passing"}, message="Reading the passing grade…")
    result = course_passing.propose(professor=professor, course=course, prompt=params["prompt"],
                                    lang=params.get("language") or "en", chat_job=job_id)
    trace(job_id, "passing_finished", ok=result["ok"], proposed=bool(result.get("passing")))
    return result


def _inbox(job_id, professor, course, params, memory):
    """The Moodle inbox: the latest messages from this group's students, answered from (task 23 step 7A)."""
    from musai.assistant import course_inbox

    started = monotonic()
    trace(job_id, "inbox_started", course_id=course.id, result={"route": "inbox"}, message=course_inbox.READING)
    result = course_inbox.propose(professor=professor, course=course, prompt=params["prompt"],
                                  lang=params.get("language") or "en", conversation=memory,
                                  on_step=lambda message: trace(job_id, "inbox_step", message=message))
    trace(job_id, "inbox_finished", ok=result["ok"], messages=(result.get("inbox") or {}).get("count", 0),
          elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _backup(job_id, professor, course, params):
    """A backup of the whole course: a card, started on Approve as the Management page starts it (task 23 step 8A)."""
    from musai.assistant import course_backups

    trace(job_id, "backup_offered", course_id=course.id, result={"route": "backup"})
    return course_backups.propose(professor=professor, course=course, lang=params.get("language") or "en",
                                  chat_job=job_id)


def _audit(job_id, professor, course, params):
    """A look over the whole course: what to fix, what could be better (`course_audit`). Reads Moodle, no AI, no writes."""
    from musai.assistant import course_audit

    started = monotonic()
    trace(job_id, "audit_started", course_id=course.id, result={"route": course_reader.AUDIT}, message=course_audit.STARTED)
    with content_moodle.connect(int(course.moodle_course_id), resolve_for_professor(professor), host=course_host(course)) as site:
        result = course_audit.propose(site, lang=params.get("language") or "en",
                                      on_step=lambda message: jobs.update(job_id, step=message))
    trace(job_id, "audit_finished", ok=True, found=result["audit"]["found"], elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _restore(job_id, professor, course, params):
    """A backup of a whole course put into this one: a card to pick the backup, a read-only check, then a typed
    phrase (task 23 step 8B)."""
    from musai.assistant import course_restores

    trace(job_id, "restore_offered", course_id=course.id, result={"route": "restore"}, message="Reading your backups…")
    return course_restores.propose(professor=professor, course=course, prompt=params["prompt"],
                                   lang=params.get("language") or "en", chat_job=job_id)


def _message(job_id, professor, course, params, memory, *, given=None):
    """A message to students: a card to approve and then confirm; sent live from the card (task 23 step 7A)."""
    from musai.assistant import course_messages

    started = monotonic()
    trace(job_id, "message_started", course_id=course.id, result={"route": "message"},
          message=course_messages.PREPARING)
    result = course_messages.propose(professor=professor, course=course, prompt=params["prompt"],
                                     lang=params.get("language") or "en", conversation=memory, chat_job=job_id,
                                     on_step=lambda message: trace(job_id, "message_step", message=message),
                                     new_conversation=bool(params.get("new_conversation")), given=given)
    trace(job_id, "message_finished", ok=result["ok"],
          recipients=len((result.get("message") or {}).get("recipients") or []),
          elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _grading(job_id, professor, course, params, memory):
    """Grading: the Grades page's preview, shown in the chat; saving is the card's second confirmation."""
    from musai.assistant import course_grading

    started = monotonic()
    trace(job_id, "grading_started", course_id=course.id, result={"route": "grading"},
          message="Reading the activities to grade…")
    result = course_grading.propose(professor=professor, course=course, prompt=params["prompt"],
                                    lang=params.get("language") or "en", conversation=memory, chat_job=job_id,
                                    on_step=lambda message: trace(job_id, "grading_step", message=message))
    trace(job_id, "grading_finished", ok=result["ok"], preview=(result.get("grading") or {}).get("preview"),
          ready=len((result.get("grading") or {}).get("targets") or {}), elapsed_ms=round((monotonic() - started) * 1000))
    return result


def _gradebook(job_id, professor, course, params, memory):
    """The Gradebook: a marks card (Approve saves in MUS+AI only), a Moodle refresh, or the Excel link."""
    started = monotonic()
    lang = params.get("language") or "en"
    trace(job_id, "gradebook_started", course_id=course.id, result={"route": course_reader.GRADEBOOK},
          message="Reading the Gradebook…")
    result = course_gradebook.propose(professor=professor, course=course, prompt=params["prompt"], lang=lang,
                                      conversation=memory, chat_job=job_id)
    if result.get("refresh"):
        result = _gradebook_refresh(job_id, professor, course, lang)
    trace(job_id, "gradebook_finished", ok=result["ok"], changes=(result.get("gradebook") or {}).get("count", 0),
          refreshed=bool(result.get("refreshed")), elapsed_ms=round((monotonic() - started) * 1000))
    return result


#: How long the chat waits for its Gradebook refresh. A read takes 10–30 s; past this the turn
#: points to the Gradebook page, where the same job keeps running.
GRADEBOOK_REFRESH_WAIT_S = 240


def _gradebook_refresh(job_id, professor, course, lang):
    """Run the Gradebook page's own Moodle read and report it in the chat.

    The read is a real `gradebook_import` job, so the Gradebook page sees it running and a second
    press (there or here) joins it instead of opening a second Moodle session. Read-only on Moodle,
    writes MUS+AI's roster and grades: the page asks no confirmation, so neither does the chat.
    """
    import time as clock

    from musai import i18n
    from musai.web import routes_course

    def turn(text, memo, **extra):
        return course_gradebook.turn(text, memo, lang, link=(f"/courses/{course.id}/grades", "Open the Gradebook",
                                                             False), **extra)

    if not course.moodle_course_id:
        return turn(i18n.translate(course_gradebook.UNAVAILABLE, lang), "Said the Gradebook is unavailable.")
    running = jobs.running_for(professor.email, routes_course.GRADEBOOK_IMPORT, target=course.id)
    import_id = running["id"] if running else jobs.start(
        routes_course.GRADEBOOK_IMPORT, owner=professor.email, params={"target": course.id, "group": course.group_code},
        work=lambda jid: routes_course._gradebook_work(jid, professor.id, course.id))
    trace(job_id, "gradebook_refresh_started", import_job=import_id, joined=bool(running),
          message="Refreshing the Gradebook from Moodle…")
    deadline, shown = monotonic() + GRADEBOOK_REFRESH_WAIT_S, 0
    while True:
        job = jobs.get(import_id, owner=professor.email) or {}
        steps = (job.get("result") or {}).get("steps") or []
        for step in steps[shown:]:
            jobs.update(job_id, step=step["msg"])  # the card shows the Moodle read's own progress
        shown = len(steps)
        if not job.get("running"):
            break
        if monotonic() > deadline:
            return turn(i18n.translate("The Gradebook refresh is still running. Open the Gradebook to follow it.", lang),
                        "Started a Gradebook refresh from Moodle; still running.")
        clock.sleep(1)
    result = job.get("result") or {}
    if not result.get("ok"):
        error = i18n.translate(result.get("error") or "The Gradebook refresh did not finish.", lang)
        return turn(i18n.translate("The Gradebook refresh did not finish: {error}", lang, error=error),
                    "Gradebook refresh from Moodle failed.")
    text = i18n.translate("**Gradebook refreshed from Moodle.** {before} → {after} students · {new} new and "
                          "{updated} updated grades.", lang, before=result.get("students_before", 0),
                          after=result.get("students_after", 0), new=result.get("grades_new", 0),
                          updated=result.get("grades_updated", 0))
    return turn(text, f"Refreshed the Gradebook from Moodle: {result.get('students_after', 0)} students.",
                refreshed=import_id, now_enrolled=result.get("students_after", 0))


def _follows_draft(actor: str, course, job_id: int, params: dict) -> bool:
    """The last turn of this conversation drafted a message: a short "Make it shorter" edits it (task 23 step 7A)."""
    from musai.assistant import course_messages

    return not params.get("new_conversation") and course_messages.follows_draft(actor, course.id, job_id)


def _propose(job_id, professor_id, params):
    result = _prepare(job_id, professor_id, params)
    if result.get("ai_off"):  # what its words ask for can still be done with a form
        result["form"] = course_forms.suggest(params["prompt"])
    return result


def _prepare(job_id, professor_id, params):
    started = monotonic()
    try:
        professor, course = _target(professor_id, params["target"])
        actor = professor.email
        if params.get("form"):
            return _by_form(job_id, professor, course, params)
        if not params.get("picture") and not params.get("documents") and course_audit.asks(params["prompt"]):
            return _audit(job_id, professor, course, params)  # it uses no AI: it works with the AI off, too
        with Session(engine) as sess:
            allowed, reason = budget.check(sess, actor, is_admin=access.is_owner(actor))
            sess.commit()
        if params.get("picture_error"):
            raise content_agent.ReviewError(params["picture_error"])
        if params.get("file_error"):
            raise content_agent.ReviewError(params["file_error"])
        documents, files = _conversation_files(professor, course, job_id, params)
        if not allowed:
            trace(job_id, "proposal_budget_blocked", course_id=course.id, reason=reason)
            raise AiStopped(reason)
        if refusals.explain(stop := gemini.stopped(), ""):
            trace(job_id, "proposal_ai_stopped", course_id=course.id)
            raise AiStopped(stop)
        plain = not params.get("picture") and not params.get("documents")
        if plain and is_grading_prompt(params["prompt"]):
            # "Grade …" / "Califica …" names its destination too (task 23 step 4).
            memory = [] if params.get("new_conversation") else content_history.memory(actor, course.id, job_id)
            return _grading(job_id, professor, course, params, memory)
        if plain and gradebook_prompt.recognized(params["prompt"]):
            # The structured "Gradebook: …" form names its destination: no router call.
            memory = [] if params.get("new_conversation") else content_history.memory(actor, course.id, job_id)
            return _gradebook(job_id, professor, course, params, memory)
        if plain and (course_reader.needs_router(params["prompt"]) or _follows_draft(actor, course, job_id, params)):
            memory = [] if params.get("new_conversation") else content_history.memory(actor, course.id, job_id)
            kind = _routed(job_id, actor, params["prompt"], memory)
            if kind == course_reader.QUESTION:
                return _answer(job_id, professor, course, params, memory, files)
            if kind == course_reader.DATES:
                return _dates(job_id, professor, course, params, memory)
            if kind == course_reader.MAPPING:
                return _mapping(job_id, professor, course, params, memory)
            if kind == course_reader.GRADEBOOK:
                return _gradebook(job_id, professor, course, params, memory)
            if kind == course_reader.PARTIALS:
                return _partials(job_id, professor, course, params, memory)
            if kind == course_reader.WEIGHTS:
                return _weights(job_id, professor, course, params, memory)
            if kind == course_reader.INBOX:
                return _inbox(job_id, professor, course, params, memory)
            if kind == course_reader.MESSAGE:
                return _message(job_id, professor, course, params, memory)
            if kind == course_reader.BACKUP:
                return _backup(job_id, professor, course, params)
            if kind == course_reader.RESTORE:
                return _restore(job_id, professor, course, params)
            if kind == course_reader.AUDIT:
                return _audit(job_id, professor, course, params)
            if kind == course_reader.PASSING:
                return _passing(job_id, professor, course, params)
            if kind == course_reader.STUDENT_DATES:
                return _student_dates(job_id, professor, course, params, memory)
            if kind == course_reader.GRADING:
                # Natural phrasings the "Grade …" fast path above does not catch (task 23 step 4).
                return _grading(job_id, professor, course, params, memory)
        trace(job_id, "proposal_started", course_id=course.id, moodle_id=course.moodle_course_id,
              message="Reading the current Moodle course…")
        host = course_host(course)
        allow_authoring = authoring_enabled(professor, course)
        snapshot_key = _snapshot_key(professor, course)
        with ExitStack() as opened:
            site = None

            def live():
                # Moodle opens only when the cached course is missing or a step needs the live site.
                nonlocal site
                if site is None:
                    site = opened.enter_context(content_moodle.connect(
                        int(course.moodle_course_id), resolve_for_professor(professor), host=host))
                    site.on_event = lambda event, **detail: trace(job_id, event, **detail)
                    site.authoring = allow_authoring
                    site.pilot_allowed = owner_pilot(professor, course)
                return site

            cached = content_snapshots.get(snapshot_key)
            snapshot = cached["snapshot"] if cached else live().snapshot()
            chooser = cached["chooser"] if cached else None
            trace(job_id, "moodle_snapshot_read", sections=len(snapshot["sections"]),
                  quizzes=len(snapshot["quizzes"]), format=snapshot["format"], cached=bool(cached),
                  age_s=cached["age_s"] if cached else 0, message="Preparing your proposal…")
            branches = ()
            if allow_authoring and snapshot.get("introduction_authoring") and params["hidden"]:
                branches = activity_catalog.authoring_branches(params["prompt"])
                if branches:
                    available = chooser if chooser is not None else live().activity_chooser()
                    chooser = available
                    if any(activity_catalog.MODULES[kind] not in available for kind in branches):
                        raise content_agent.ReviewError("This Moodle site doesn't offer that activity type, so it can't be added here. Choose another type, or ask your Moodle administrator to turn it on.")
                    trace(job_id, "activity_branches_loaded", branches=list(branches))
            if not cached:
                content_snapshots.put(snapshot_key, snapshot, chooser)
            proposal = _generate_review(job_id, course, actor, params, snapshot,
                                        allow_authoring=allow_authoring, activity_branches=branches,
                                        documents=documents, files=files)
            _label_edits(job_id, course, actor, params, proposal, live, files)
            _refuse_graded_removal(course, proposal)
            settings_version = None
            if len(proposal.actions) == 1 and proposal.actions[0].settings_only():
                settings_version = live().preview_quiz_settings(proposal.actions[0])
        trace(job_id, "proposal_validated", actions=[action.kind for action in proposal.actions],
              elapsed_ms=round((monotonic() - started) * 1000))
        review = {"proposal": proposal.model_dump(mode="json"), "hidden": params["hidden"],
                  "before": content_agent.fingerprint(snapshot), "moodle_id": str(course.moodle_course_id),
                  "course_settings": content_agent.settings_fingerprint(snapshot),
                  "moodle_host": host, "settings_version": settings_version,
                  "current_format": snapshot["format"], "section_zero_above_tabs": snapshot.get("section_zero_above_tabs"),
                  "picture": params.get("picture")}
        if documents:
            review["documents"] = documents
        if branches:
            review["activity_branches"] = list(branches)
        if params["auto_approve"] and content_agent.eligible_for_auto_approval(proposal, hidden=params["hidden"]):
            review["decision"] = "auto"
            jobs.update(job_id, result=review)
            return {**review, **_apply(job_id, professor_id, course.id, review)}
        return {"ok": True, **review}
    except AiStopped as exc:
        trace(job_id, "proposal_failed", error_type="AiStopped", reason=exc.reason)
        return {"ok": False, "error": str(exc), "ai_off": exc.reason}
    except (content_agent.ReviewError, MoodleSourceError, CredentialsMissing) as exc:
        trace(job_id, "proposal_failed", error_type=type(exc).__name__, validation_issues=getattr(exc, "issues", []))
        return {"ok": False, "error": str(exc)}
    except BrowserError:
        trace(job_id, "proposal_failed", error_type="BrowserError")
        return {"ok": False, "error": "Moodle did not respond. Try preparing the proposal again."}


@_drops_course_copies
def _apply_restore(job_id, professor_id, course_id, review, path):
    wrote = False

    def mark_write():
        nonlocal wrote
        if not wrote:
            jobs.update(job_id, result={"check_moodle": True})
            wrote = True

    def progress(message):
        jobs.update(job_id, step=message)

    try:
        professor, course = _target(professor_id, course_id)
        content_moodle.require(authoring_enabled(professor, course), "Editing isn't turned on for this course, so here I can only change a quiz's dates, time limit or attempts. To create or change content, open one of your own courses, or add Capacitación in Settings.")
        _require_review_target(course, review)
        metadata = review["restore_file"]
        with path.open("rb") as archive:
            digest = hashlib.file_digest(archive, "sha256").hexdigest()
        content_moodle.require(digest == metadata["sha256"], "The upload changed. Choose the backup again.")
        progress("Checking the destination for the quiz restore…")
        host = course_host(course)
        env = "staging" if host == CAPACITACION else "prod"
        with content_moodle.connect(int(course.moodle_course_id), resolve_for_professor(professor), host=host) as site:
            site.on_event = lambda event, **detail: trace(job_id, event, **detail)
            site.authoring = True
            site.pilot_allowed = owner_pilot(professor, course)
            snapshot = site.snapshot()
            proposal = content_agent.validated(json.dumps(review["proposal"]), snapshot, hidden=True)
            action = proposal.actions[0]
            approved = review["proposal"]["actions"][0]
            content_moodle.require(action.section_id == approved["section_id"],
                                   "The approved tab changed. Request a new restore preview.")
            with Session(engine) as sess:
                audit.log(sess, "activity_restore_attempt", actor=professor.email, env=env,
                          target=review["moodle_id"], dry_run=False,
                          detail={"job": job_id, "tab": action.section or action.name, "sha256": digest})
                sess.commit()
            saved = activity_restore.restore(site, path, metadata, action, progress, mark_write)
            synced = activitysync.after_write(engine, job_id, professor.id, course,
                                              lambda: snapshot_from_editor(site),
                                              required_ids=[saved["id"]])
        with Session(engine) as sess:
            audit.log(sess, "activity_restore_verified", actor=professor.email, env=env,
                      target=review["moodle_id"], dry_run=False, detail={"job": job_id, **saved})
            sess.commit()
        return {"ok": True, "check_moodle": False, "completed": [{"kind": "restore_activity", **saved}],
                "activity_sync": synced}
    except (MoodleSourceError, content_agent.ReviewError, CredentialsMissing, RestoreAborted, BrowserError, OSError) as exc:
        trace(job_id, "activity_restore_failed", error_type=type(exc).__name__, check_moodle=wrote)
        error = "Moodle did not complete verification." if isinstance(exc, (BrowserError, OSError)) else str(exc)
        return {"ok": False, "error": error, "check_moodle": wrote}
    finally:
        path.unlink(missing_ok=True)


@_drops_course_copies
def _apply(job_id, professor_id, course_id, review, *, continuing=False):
    completed = list(review.get("completed", [])) if continuing else []
    removed = []
    checkpoint = review.get("checkpoint") if continuing else None
    attempted = False
    operation = None
    started = monotonic()
    host = _review_host(review)
    env = "staging" if host == CAPACITACION else "prod"
    syllabus_build = bool(review.get("syllabus_plan_id"))
    try:
        professor, course = _target(professor_id, course_id)
        _require_review_target(course, review)
        allow_authoring = authoring_enabled(professor, course)
        hidden = review["hidden"]
        branches = tuple(review.get("activity_branches", ()))
        if syllabus_build and not (allow_authoring and hidden):
            raise content_agent.ReviewError("A syllabus build creates hidden activities in a course you can edit.")
        trace(job_id, "apply_started", course_id=course_id, moodle_id=review["moodle_id"],
              decision=review["decision"], hidden=hidden, continuing=continuing,
              message="Checking the Moodle course…")
        if review.get("safety"):
            _safety_backup(job_id, professor, course)
        with content_moodle.connect(int(course.moodle_course_id), resolve_for_professor(professor), host=host) as site:
            site.on_event = lambda event, **detail: trace(job_id, event, **detail)
            site.authoring = allow_authoring
            site.pilot_allowed = owner_pilot(professor, course)
            snapshot = site.snapshot()
            fingerprint = content_agent.fingerprint(snapshot)
            if continuing:
                model = content_agent.SyllabusProposal if syllabus_build else content_agent.Proposal
                proposal = model.model_validate(review["proposal"], context={"syllabus_build": syllabus_build})
                if not allow_authoring or not content_agent.can_continue_batch(proposal, hidden=hidden):
                    checkpoint = None
                    raise content_agent.ReviewError("This proposal cannot be continued.")
                if fingerprint != checkpoint["fingerprint"]:
                    following = proposal.actions[len(completed)]
                    if following.kind in _CREATED_MODULES and not following.section_id:
                        following.section_id = next((item["id"] for item in completed if item["kind"] == "section"
                                                     and item["name"].casefold() == following.section.casefold()), None)
                    try:
                        adopted = content_resume.reconcile(checkpoint.get("inventory"),
                                                           content_resume.inventory(site.state()),
                                                           following, hidden=hidden)
                    except content_resume.ResumeRefused as exc:
                        if not exc.keep:
                            checkpoint = None
                        raise content_agent.ReviewError(str(exc)) from exc
                    completed.append(adopted)
                    with Session(engine) as sess:
                        audit.log(sess, "content_apply_adopted", actor=professor.email, env=env,
                                  target=review["moodle_id"], dry_run=False,
                                  detail={"job": job_id, "course_id": course.id, "operation": following.kind,
                                          "name": following.name, "verified": adopted})
                        sess.commit()
                    checkpoint = _checkpoint(site, len(completed))
                    trace(job_id, "action_adopted", operation=following.kind, index=len(completed) - 1,
                          moodle_object_id=adopted["id"], result={"completed": completed, "checkpoint": checkpoint},
                          message="Found the tab MUS+AI added before it stopped.")
            else:
                changed = not syllabus_build and fingerprint != review["before"]
                if changed and not (content_agent.creates_only(review["proposal"])
                                    and review.get("course_settings") == content_agent.settings_fingerprint(snapshot)):
                    raise content_agent.ReviewError("The Moodle course changed. Request a new proposal.")
                proposal = content_agent.validated(json.dumps(review["proposal"]), snapshot, hidden=hidden,
                                                   allow_authoring=allow_authoring, syllabus_build=syllabus_build,
                                                   activity_branches=branches, picture=review.get("picture"),
                                                   documents=review.get("documents"))
                if changed:
                    # The proposal may come from the course copy of task 18, or the professor changed
                    # something by hand meanwhile. New items that still check out exactly the same
                    # against the live course go ahead; anything else needs a fresh proposal.
                    if proposal.model_dump(mode="json")["actions"] != review["proposal"]["actions"]:
                        raise content_agent.ReviewError("The Moodle course changed. Request a new proposal.")
                    trace(job_id, "course_changed_elsewhere",
                          message="The course changed in Moodle since the proposal; the new items still fit.")
            if branches:
                available = site.activity_chooser()
                if (not hidden or not snapshot.get("introduction_authoring")
                        or not set(branches) <= activity_catalog.BRANCHES.keys()
                        or any(activity_catalog.MODULES[kind] not in available for kind in branches)
                        or any(action.kind not in ("section", *branches, *content_agent.EXISTING_ACTIONS) and not action.files
                               for action in proposal.actions)):
                    raise content_agent.ReviewError("The reviewed activity types are no longer available here.")
            picture = review.get("picture")
            picture_blob = None
            if any(a.image for a in proposal.actions):
                try:
                    picture_blob = attachments.load(professor_id, picture or {})
                except attachments.PictureRefused as exc:
                    raise content_agent.ReviewError(str(exc)) from None
            shared = []
            if any(a.files for a in proposal.actions):
                try:
                    shared = [(document, attachments.load_document(professor_id, document))
                              for document in review.get("documents") or []]
                except attachments.FileRefused as exc:
                    raise content_agent.ReviewError(str(exc)) from None
            if review["decision"] == "auto" and not content_agent.eligible_for_auto_approval(proposal, hidden=hidden):
                raise content_agent.ReviewError("These changes need your approval.")
            if any(a.kind in content_agent.REMOVALS for a in proposal.actions) and not (
                review["decision"] == "approve" and review.get("removal_reviewed") and review.get("removal_confirmed")
            ):
                raise content_agent.ReviewError("Removing content requires two confirmations.")
            _refuse_graded_removal(course, proposal)
            if any(action.kind == "remove_many" and action.affected != approved["affected"]
                   for action, approved in zip(proposal.actions, review["proposal"]["actions"])):
                raise content_agent.ReviewError("The Moodle course changed. Request a new proposal.")

            def progress(message):
                jobs.update(job_id, step=message)

            def on_removed(entries):
                removed.extend(entries)
                jobs.update(job_id, result={"removed": _counts(removed)})
                with Session(engine) as sess:
                    audit.log(sess, "content_removed", actor=professor.email, env=env, target=review["moodle_id"],
                              dry_run=False, detail={"job": job_id, "course_id": course.id, "removed": entries})
                    sess.commit()
                _forget(course, entries)

            save_checkpoints = content_agent.can_continue_batch(proposal, hidden=hidden)
            if save_checkpoints and not continuing:
                checkpoint = _checkpoint(site, 0, fingerprint)
                jobs.update(job_id, result={"checkpoint": checkpoint})
            created_tabs = {item["name"].casefold(): item["id"] for item in completed if item["kind"] == "section"}
            created_modules = [item["id"] for item in completed if item["kind"] in _CREATED_MODULES]
            for index, action in enumerate(proposal.actions[len(completed):], start=len(completed)):
                if save_checkpoints and _pause_wanted(job_id):
                    trace(job_id, "apply_paused", verified_actions=len(completed),
                          message="Paused. Continue when you are ready.")
                    return {"ok": False, "paused": True, "error": "Paused.", "check_moodle": False,
                            "completed": completed, "checkpoint": checkpoint}
                operation = action.kind
                if operation in _CREATED_MODULES and not action.section_id:
                    action.section_id = created_tabs.get(action.section.casefold())
                    if not action.section_id:
                        raise content_agent.ReviewError("The activity's tab has not been verified in Moodle.")
                if operation == "move" and not action.section_id:
                    action.section_id = created_tabs[action.section.casefold()]
                if operation == "move_tab" and not action.affected[0]["id"]:
                    action.affected[0]["id"] = created_tabs[action.affected[0]["name"].casefold()]
                detail = {"job": job_id, "course_id": course.id, "operation": operation,
                          "host": host, "name": action.name, "format": action.format, "approval": review["decision"]}
                with Session(engine) as sess:
                    audit.log(sess, "content_apply_attempt", actor=professor.email, env=env,
                              target=review["moodle_id"], dry_run=False, detail=detail)
                    sess.commit()
                attempted = True
                trace(job_id, "action_started", operation=operation, index=index,
                      result={"active_action": index, "partial_activity": None,
                              "partial_quiz": None, "partial_quiz_progress": 0},
                      message={"format": "Changing the course format…", "section": "Adding the tab…",
                               "quiz": "Creating the quiz…", "move_quiz": "Moving the quiz…",
                               "edit_quiz": "Updating the quiz settings…", "rename_tab": "Renaming the tab…",
                               "remove_quiz": "Removing the quiz…", "move_tab": "Moving the tab…",
                               "label": "Creating the label…", "forum": "Creating the discussion forum…",
                               "page": "Creating the page…",
                               "book": "Creating the book and its chapters…", "assignment": "Creating the homework…",
                               "choice": "Creating the check-in poll…", "backup_activity": "Preparing the activity backup…",
                               "hide": "Hiding it from students…", "show": "Showing it to students…",
                               "rename": "Changing the names…", "move": "Moving the activities…",
                               "edit_label": "Changing the label's text…",
                               "remove": "Removing it from Moodle…", "remove_many": "Deleting from Moodle…",
                               }.get(operation, "Creating the Moodle activity…"))
                pictured = {"picture": picture, "picture_blob": picture_blob} if action.image else {}
                if action.kind == "format":
                    saved = site.format(action.format)
                elif action.kind == "section":
                    saved = site.section(action.name, hidden=hidden, progress=progress)
                    created_tabs[action.name.casefold()] = saved["id"]
                elif operation == "quiz":
                    saved = site.quiz(action, hidden=hidden, progress=progress)
                elif operation == "move_tab":
                    saved = content_changes.move_tab(site, action)
                elif syllabus_build and operation in content_agent.SYLLABUS_RESOURCES:
                    saved = content_lesson.resource(site, action, hidden=hidden, progress=progress, syllabus_build=True)
                elif operation in branches and operation == "page":
                    saved = content_lesson.resource(site, action, hidden=hidden, progress=progress, syllabus_build=True,
                                                    **pictured)
                elif action.files:
                    saved = content_activities.create(site, action, progress=progress, documents=shared)
                elif operation in branches and operation in activity_catalog.EXTENDED_KINDS:
                    saved = content_activities.create(site, action, progress=progress)
                elif operation in content_agent.LESSON_ACTIONS:
                    saved = content_lesson.resource(site, action, hidden=hidden, progress=progress,
                                                    **pictured)
                elif operation in ("hide", "show"):
                    saved = content_changes.set_visibility(site, action, progress=progress)
                elif operation in ("rename", "move"):
                    saved = getattr(content_changes, operation)(site, action, progress=progress)
                elif operation == "edit_label":
                    saved = label_text.write(site, action)
                elif operation == "remove":
                    saved = site.remove(action)
                elif operation == "remove_many":
                    saved = site.remove_many(action, progress=progress, on_removed=on_removed)
                elif operation == "backup_activity":
                    saved = activity_backup.create(site, action.affected[0], professor_id=professor.id,
                                                   course_id=course.id, job_id=job_id, progress=progress)
                elif review.get("settings_version") and action.settings_only():
                    saved = site.change_existing(action, progress=progress, settings_version=review["settings_version"])
                else:
                    saved = site.change_existing(action, progress=progress)
                completed.append({"kind": action.kind, **saved})
                updates = {"completed": completed, "active_action": None, "partial_quiz": None, "partial_activity": None}
                if operation in _CREATED_MODULES:
                    created_modules.append(saved["id"])
                if operation in _CREATED_MODULES or operation == "section":
                    updates["activity_sync"] = activitysync.receipt(course, job_id, required_ids=created_modules)
                trace(job_id, "action_verified", operation=operation, index=index, moodle_object_id=saved.get("id"),
                      result=updates)
                with Session(engine) as sess:
                    audit.log(sess, "content_apply_verified", actor=professor.email, env=env,
                              target=review["moodle_id"], dry_run=False, detail={**detail, "verified": saved})
                    sess.commit()
                if operation in ("remove", "remove_quiz"):
                    _forget(course, action.affected)
                if save_checkpoints and len(completed) < len(proposal.actions):
                    checkpoint = _checkpoint(site, len(completed))
                    jobs.update(job_id, result={"checkpoint": checkpoint})
            sync_result = {}
            if created_tabs or created_modules or {"rename", "rename_tab", "move", "move_tab", "edit_label"} & {item["kind"] for item in completed}:
                sync_result["activity_sync"] = activitysync.after_write(
                    engine, job_id, professor.id, course, lambda: snapshot_from_editor(site),
                    required_ids=created_modules,
                )
        trace(job_id, "apply_verified", count=len(completed), elapsed_ms=round((monotonic() - started) * 1000))
        return {"ok": True, "completed": completed, "checkpoint": None, "paused": False, **sync_result}
    except (content_agent.ReviewError, MoodleSourceError, CredentialsMissing, BrowserError) as exc:
        error = "Moodle stopped responding." if isinstance(exc, BrowserError) else str(exc)
        trace(job_id, "apply_failed", operation=operation, error_type=type(exc).__name__,
              verified_actions=len(completed), elapsed_ms=round((monotonic() - started) * 1000))
        with Session(engine) as sess:
            job = sess.get(JobRequest, job_id)
            if job:
                audit.log(sess, "content_apply_failed", actor=job.requested_by, env=env,
                          target=review["moodle_id"], dry_run=not attempted,
                          detail={"job": job_id, "course_id": course_id, "operation": operation, "error": error})
                if removed:  # what a stopped bulk deletion did delete belongs in the course's history
                    audit.log(sess, "content_apply_verified", actor=job.requested_by, env=env,
                              target=review["moodle_id"], dry_run=False,
                              detail={"job": job_id, "course_id": course_id, "operation": operation,
                                      "verified": _counts(removed)})
                sess.commit()
        return {"ok": False, "error": error, "check_moodle": attempted or continuing,
                "completed": completed, "checkpoint": checkpoint, "paused": False}
    finally:
        with _pausing_lock:
            _pausing.discard(job_id)


def _counts(removed):
    return {"activities": sum(entry["type"] == "activity" for entry in removed),
            "tabs": sum(entry["type"] == "section" for entry in removed),
            "text": any(entry["type"] == "text" for entry in removed)}


def _forget(course, entries):
    """Moodle no longer has these: MUS+AI's pages stop listing them. A failure here never undoes a verified deletion."""
    cmids = [entry["id"] for entry in entries if entry.get("type") not in ("section", "text")]
    if not cmids:
        return
    try:
        with Session(engine) as sess:
            activitymap.forget(sess, course.id, cmids)
            sess.commit()
    except Exception:
        _log.exception("Could not drop the records of activities deleted in Moodle (course %s)", course.id)


def _safety_backup(job_id, professor, course):
    """The backup a bulk deletion makes first, unless the professor unticked it. If it fails, nothing is deleted."""
    from musai import transfer

    jobs.update(job_id, step="Backing up this course before deleting…")
    try:
        backup = transfer.run_backup(professor, course, on_step=lambda message: jobs.update(job_id, step=message))
    except (transfer.TransferRefused, MoodleSourceError, CredentialsMissing, BrowserError) as exc:
        backup = {"error": str(exc)}
    if not backup.get("ok") or not backup.get("file"):
        trace(job_id, "safety_backup_failed", error=str(backup.get("error") or ""))
        raise content_agent.ReviewError("The safety backup failed, so nothing was deleted. Try again, or switch the safety backup off.")
    name = Path(backup["file"]).name
    jobs.update(job_id, result={"safety_backup": {
        "file": name, "download": f"/courses/{course.id}/backup/download?file={quote(name)}"}})


def _refuse_graded_removal(course, proposal):
    """Never delete an activity that holds student grades in MUS+AI: that is student work."""
    from sqlmodel import select

    from musai.models import Activity, Grade

    for action in proposal.actions:
        if (action.kind not in content_agent.REMOVALS or not action.affected
                or all(item.get("type") in ("section", "text") for item in action.affected)):
            continue
        with Session(engine) as sess:
            graded = {str(cmid) for cmid in sess.exec(
                select(Activity.moodle_cmid).join(Grade, Activity.id == Grade.activity_id).where(
                    Activity.course_id == course.id, Activity.moodle_cmid.in_(
                        [int(item["id"]) for item in action.affected if item.get("type") not in ("section", "text")]),
                    Grade.value.is_not(None), Grade.value > 0).distinct())}
        if graded and action.kind == "remove_many":
            content_agent.keep_graded(action, graded)
            if action.affected:
                continue
            raise content_agent.ReviewError("Every activity there has student grades in MUS+AI, so the Course Assistant "
                                            "will not delete them. Hide them instead, or delete them in Moodle yourself.")
        if graded:
            raise content_agent.ReviewError("This activity has student grades in MUS+AI, so the Course Assistant "
                                            "will not delete it. Hide it instead, or delete it in Moodle yourself.")


def _checkpoint(site, count, fingerprint=None):
    """What `content_resume.reconcile` compares with when the build continues."""
    return {"count": count, "fingerprint": fingerprint or content_agent.fingerprint(site.snapshot()),
            "inventory": content_resume.inventory(site.state())}
