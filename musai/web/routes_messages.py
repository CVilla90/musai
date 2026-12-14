"""Compose a message for selected students and review the delivery receipts."""

from itertools import islice
from uuid import uuid4

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from itsdangerous import BadData, URLSafeSerializer
from sqlmodel import Session

from musai.automation.messaging import MessagingRefused
from musai.config import settings
from musai.db import engine
from musai.messaging import jobs, store
from musai.web.app import templates
from musai.web.deps import my_course, owned_course, owned_job

router = APIRouter()
HISTORY_LIMIT = 25


def _token_signer():
    return URLSafeSerializer(settings.session_secret, salt="course-message")


def _render(request, professor, course, *, error=None, body="", selected=()):
    with Session(engine) as sess:
        students = store.enrolled_students(sess, course.id)
        history = list(islice(jobs.course_sends(sess, course.id, professor.email), HISTORY_LIMIT))
        for batch in store.history(sess, course.id, HISTORY_LIMIT, deliveries_only=True):
            history.append({
                "created_at": batch.created_at, "status": "done" if batch.ok else "failed",
                "params": {"body": batch.body, "recipients": [
                    {"matricula": r.matricula, "full_name": r.full_name}
                    for r in batch.recipients if r.included
                ]},
                "result": {"delivery_unknown": not batch.ok},
            })
    history.sort(key=lambda item: item["created_at"], reverse=True)
    return templates.TemplateResponse(request=request, name="course_messages.html", context={
        "course": course, "students": students, "history": history[:HISTORY_LIMIT],
        "request_token": _token_signer().dumps([professor.id, course.id, uuid4().hex]),
        "error": error, "body": body, "selected": set(selected),
    }, status_code=400 if error else 200)


@router.get("/courses/{course_id}/mensajes", response_class=HTMLResponse)
def page(request: Request, course_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
    return _render(request, professor, course)


@router.post("/courses/{course_id}/mensajes/run", response_class=HTMLResponse)
def run(request: Request, course_id: int, request_token: str = Form(""),
        body: str = Form(""), confirmed: str = Form(""), recipients: list[str] = Form([])):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id)
    try:
        professor_id, token_course_id, request_id = _token_signer().loads(request_token)
    except (BadData, ValueError, TypeError):
        raise HTTPException(403, "Reload Messages before sending.") from None
    if (professor_id, token_course_id) != (professor.id, course.id):
        raise HTTPException(403, "Reload Messages before sending.")
    try:
        job_id = jobs.start_selected(course_id, professor_id=professor.id, owner=professor.email,
                                     request_id=request_id, confirmed=confirmed == "yes",
                                     body=body, matriculas=recipients)
    except MessagingRefused as exc:
        return _render(request, professor, course, error=str(exc), body=body, selected=recipients)
    return RedirectResponse(f"/courses/{course_id}/mensajes#message-{job_id}", status_code=303)


@router.post("/courses/{course_id}/mensajes/inbox", response_class=HTMLResponse)
def inbox(request: Request, course_id: int):
    from musai.messaging.inbox import read_course_inbox

    with Session(engine) as sess:
        professor, _ = owned_course(request, sess, course_id)
        professor_id = professor.id
    try:
        context = read_course_inbox(professor_id, course_id)
    except MessagingRefused as exc:
        context = {"error": str(exc)}
    return templates.TemplateResponse(request=request, name="course_inbox.html", context=context,
                                      headers={"Cache-Control": "private, no-store"})


@router.get("/messaging-jobs/{job_id}", response_class=HTMLResponse)
def poll(request: Request, job_id: int):
    job = owned_job(request, jobs.get_job(job_id))
    if job["kind"] != jobs.COURSE_SEND:
        raise HTTPException(404, "No such delivery.")
    with Session(engine) as sess:
        my_course(request, sess, job["params"]["course_id"])
    return templates.TemplateResponse(request=request, name="message_progress.html", context={"job": job})
