"""Local syllabus intake and saved planning previews for the open course."""

import hmac
import json
from datetime import datetime

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy import update
from sqlmodel import Session

from musai import jobs, metering
from musai.ai import budget, gemini, refusals
from musai.config import settings
from musai.coursebuild import content_agent, syllabus
from musai.db import engine
from musai.models import JobRequest
from musai.moodle_spaces import course_host
from musai.web.deps import owned_course
from musai.web.language import current

router = APIRouter(prefix="/courses/{course_id}/syllabus")
KIND = "syllabus_plan"
_PRIVATE = {"Cache-Control": "private, no-store"}


def _token(professor, course):
    return hmac.digest(settings.session_secret.encode(),
                       f"syllabus:{professor.id}:{course.id}".encode(), "sha256").hex()


def _redirect(course_id, job_id=None):
    path = f"/courses/{course_id}/workspace/content"
    if job_id is not None:
        path += f"?plan={job_id}#syllabus-workflow"
    return RedirectResponse(path, status_code=303, headers=_PRIVATE)


def request_upload(request, professor, course, prompt, *, pasted_text="", error=None):
    prompt = prompt or "Plan this course from the pasted syllabus."
    with Session(engine, expire_on_commit=False) as sess:
        job = JobRequest(kind=KIND, requested_by=professor.email, status="done",
                         params_json=json.dumps({"target": course.id, "prompt": prompt}),
                         result_json=json.dumps({"needs_file": True}))
        sess.add(job)
        sess.commit()
    if pasted_text or error:
        return _intake(request, course.id, job.id, error, pasted_text=pasted_text or None)
    return _redirect(course.id, job.id)


def _get_plan(professor, course, plan_id):
    job = jobs.get(plan_id, owner=professor.email)
    if not job or job["kind"] != KIND or job["params"].get("target") != course.id:
        raise HTTPException(404, "No such syllabus plan.")
    return job


def context(professor, course, plan_id):
    from musai.web import routes_content

    plan_job = _get_plan(professor, course, plan_id)
    values = {"plan_job": plan_job, "syllabus_csrf": _token(professor, course), "syllabus_text_limit": syllabus.MAX_TEXT}
    if plan_job["result"].get("plan") and not plan_job["result"].get("build_job_id"):
        values["build_available"] = routes_content.authoring_enabled(professor, course) and routes_content.enabled(professor, course)
        if values["build_available"]:
            try:
                syllabus.build_proposal(syllabus.Plan.model_validate(plan_job["result"]["plan"]))
            except content_agent.ReviewError as exc:
                values["syllabus_build_error"] = str(exc)
    return values


@router.get("")
def page(request: Request, course_id: int, plan: int | None = None):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    if plan is not None:
        _get_plan(professor, course, plan)
    return _redirect(course_id, plan)


def _intake(request, course_id, plan_id, message=None, *, pasted_text=None):
    from musai.web.routes_course import course_workspace

    request.state.syllabus_error = message
    request.state.syllabus_text = pasted_text
    return course_workspace(request, course_id, area="content", plan=plan_id)


def _accepts_file(job):
    return job["result"].get("needs_file") or (
        job["status"] == "failed" and bool(job["params"].get("prompt")))


@router.post("")
def create(request: Request, course_id: int, csrf: str = Form(""), plan_id: int = Form(0),
           file: UploadFile | None = File(None), send_to_gemini: str = Form(""),
           source_kind: str = Form("file"), syllabus_text: str = Form("", max_length=syllabus.MAX_TEXT)):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    if not hmac.compare_digest(csrf.encode(), _token(professor, course).encode()):
        raise HTTPException(403, "Reload the syllabus planner and try again.")
    prior = _get_plan(professor, course, plan_id)
    if not _accepts_file(prior):
        return _redirect(course_id, plan_id)
    try:
        if source_kind == "paste":
            source = syllabus_text.replace("\x00", "").strip()
            if not source:
                return _intake(request, course_id, plan_id, "Paste the syllabus text.", pasted_text=source)
        elif file is None:
            return _intake(request, course_id, plan_id, "Choose a syllabus file.")
        else:
            source = syllabus.extract(file.filename or "", file.file.read(syllabus.MAX_FILE + 1))
    except syllabus.SyllabusError as exc:
        return _intake(request, course_id, plan_id, str(exc))
    finally:
        if file is not None:
            file.file.close()
    language = current(request)
    prompt = prior["params"]["prompt"]
    weeks = syllabus.section_count(prompt, source)
    cloud = send_to_gemini == "yes"
    params = {"target": course.id, "weeks": weeks, "prompt": prompt, "mode": "gemini" if cloud else "local"}
    result = {} if cloud else _result(syllabus.draft(source, course.subject, weeks, language))
    with Session(engine) as sess:
        # The second submission of the same upload sees the existing plan or in-flight request.
        changed = sess.execute(update(JobRequest).where(
            JobRequest.id == plan_id, JobRequest.kind == KIND, JobRequest.requested_by == professor.email,
            JobRequest.status == prior["status"], JobRequest.result_json == json.dumps(prior["result"]),
        ).values(status="pending" if cloud else "done", params_json=json.dumps(params),
                 created_at=datetime.utcnow(), finished_at=None if cloud else datetime.utcnow(),
                 result_json=json.dumps(result))).rowcount
        sess.commit()
    if cloud and changed == 1:
        try:
            jobs.launch(plan_id, KIND, owner=professor.email, params=params,
                        work=lambda _: _gemini_plan(professor.email, professor.is_admin, course.id,
                                                    course.subject, language, weeks, source, prompt))
        except RuntimeError:
            jobs.update(plan_id, status="failed", finished_at=datetime.utcnow(), result={"ok": False})
    return _redirect(course_id, plan_id)


@router.get("/{job_id}/status")
def status(request: Request, course_id: int, job_id: int):
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    return templates.TemplateResponse(request=request, name="syllabus_status.html", context={
        "course": course, **context(professor, course, job_id),
    }, headers=_PRIVATE)


def _editable_plan(sess, professor, course, job_id, revision):
    saved = sess.get(JobRequest, job_id)
    if (not saved or saved.kind != KIND or saved.requested_by != professor.email
            or json.loads(saved.params_json).get("target") != course.id):
        raise HTTPException(404, "No such syllabus plan.")
    result = json.loads(saved.result_json)
    if (saved.status != "done" or not result.get("plan") or result.get("build_job_id")
            or result.get("revision", 0) != revision):
        raise HTTPException(409, "The draft has changed. Reload it before continuing.")
    return saved, result


def _save_plan(sess, saved, result):
    changed = sess.execute(update(JobRequest).where(
        JobRequest.id == saved.id, JobRequest.result_json == saved.result_json, JobRequest.status == "done",
    ).values(result_json=json.dumps(result)).execution_options(synchronize_session=False)).rowcount
    if changed != 1:
        raise HTTPException(409, "The draft has changed. Reload it before continuing.")


@router.post("/{job_id}/activities/{topic_index}/{task_index}")
def edit_activity(request: Request, course_id: int, job_id: int, topic_index: int, task_index: int,
                  csrf: str = Form(...), revision: int = Form(...), question_index: int | None = Form(None),
                  title: str = Form("", max_length=160), description: str = Form("", max_length=1200),
                  text: str = Form("", max_length=1000), choice: list[str] = Form([]),
                  correct: int | None = Form(None), truth: bool | None = Form(None),
                  left: list[str] = Form([]), right: list[str] = Form([])):
    with Session(engine) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _token(professor, course).encode()):
            raise HTTPException(403, "Reload the syllabus planner and try again.")
        saved, result = _editable_plan(sess, professor, course, job_id, revision)
        sections = result["plan"]["sections"]
        if not (0 <= topic_index < len(sections) and 0 <= task_index < len(sections[topic_index]["tasks"])):
            raise HTTPException(404, "No such draft activity.")
        task = sections[topic_index]["tasks"][task_index]
        anchor = f"syllabus-task-{topic_index}-{task_index}"
        try:
            if question_index is None:
                edited = syllabus.Task.model_validate({**task, "title": title.strip(), "description": description.strip()})
                task.update(title=edited.title, description=edited.description)
            else:
                questions = task.get("questions", [])
                if not 0 <= question_index < len(questions):
                    raise HTTPException(404, "No such draft question.")
                edited = content_agent.Question.model_validate({
                    "type": questions[question_index].get("type", "multichoice"), "text": text,
                    "choices": choice, "correct": correct, "truth": truth,
                    "pairs": [{"left": a, "right": b} for a, b in zip(left, right, strict=True)],
                })
                if any(edited.text.casefold() == q["text"].casefold()
                       for index, q in enumerate(questions) if index != question_index):
                    raise ValueError("Duplicate question")
                questions[question_index] = edited.model_dump()
                anchor += f"-question-{question_index}"
        except (ValidationError, ValueError) as exc:
            raise HTTPException(422, "Check that the fields are filled in and the answers are valid.") from exc
        result["revision"] = revision + 1
        _save_plan(sess, saved, result)
        sess.commit()
    if request.headers.get("accept") == "application/json":
        return Response(status_code=204, headers=_PRIVATE)
    return RedirectResponse(f"/courses/{course_id}/workspace/content?plan={job_id}#{anchor}", 303, headers=_PRIVATE)


@router.post("/{job_id}/build")
def build(request: Request, course_id: int, job_id: int, csrf: str = Form(...), revision: int = Form(...)):
    from musai.web import routes_content

    with routes_content._start_lock, Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _token(professor, course).encode()):
            raise HTTPException(403, "Reload the syllabus planner and try again.")
        if not (routes_content.authoring_enabled(professor, course) and routes_content.enabled(professor, course)):
            raise HTTPException(409, "Building from a syllabus is available in Capacitación.")
        existing = _get_plan(professor, course, job_id)["result"].get("build_job_id")
        if existing:
            return routes_content._redirect(course_id, existing)
        saved, result = _editable_plan(sess, professor, course, job_id, revision)
        running = jobs.running_for(professor.email, routes_content.KIND, target=str(course_id))
        if running:
            return routes_content._redirect(course_id, running["id"])
        if jobs.course_busy(course_id):
            raise HTTPException(409, jobs.COURSE_BUSY)
        try:
            proposal = syllabus.build_proposal(syllabus.Plan.model_validate(result["plan"]))
        except content_agent.ReviewError as exc:
            raise HTTPException(422, str(exc)) from exc
        params = {"target": course_id, "syllabus_plan_id": job_id}
        review = {"proposal": proposal.model_dump(mode="json"), "decision": "approve", "hidden": True,
                  "moodle_id": str(course.moodle_course_id), "moodle_host": course_host(course),
                  "syllabus_plan_id": job_id}
        run = JobRequest(kind=routes_content.KIND, requested_by=professor.email,
                         params_json=json.dumps(params), result_json=json.dumps(review))
        sess.add(run)
        sess.flush()
        result["build_job_id"] = run.id
        _save_plan(sess, saved, result)
        sess.commit()
        routes_content.trace(run.id, "review_decided", course_id=course.id, decision="approve")
        jobs.launch(run.id, "content_apply", owner=professor.email, params=params,
                    work=lambda _: routes_content._apply(run.id, professor.id, course.id, review), writes=course.id)
        return routes_content._redirect(course_id, run.id)


def _result(plan):
    return {"ok": True, "plan": plan.model_dump(), "task_count": sum(len(s.tasks) for s in plan.sections)}


def _gemini_plan(actor, is_admin, course_id, subject, language, weeks, extracted_text, prompt=""):
    with Session(engine) as sess:
        allowed, _ = budget.check(sess, actor, is_admin=is_admin)
        sess.commit()
    if not allowed:
        return {"ok": False, "reason": "budget"}
    contents = json.dumps({"course": subject, "language": language, "sections_requested": weeks,
                           "professor_request": prompt, "syllabus_source": extracted_text}, ensure_ascii=False)
    result = gemini.generate(system=syllabus.AI_SYSTEM, contents=contents, profile=syllabus.AI_PROFILE,
                             response_schema=syllabus.AI_SCHEMA)
    if result.calls:
        with Session(engine) as sess:
            budget.record(sess, actor, result)
            sess.commit()
        metering.record_safely(actor, "syllabus_draft", detail=str(course_id), requests=result.calls,
                               tokens_in=result.tokens_in, tokens_out=result.tokens_out, model=result.model)
    if not result.ok:
        return {"ok": False, "reason": "provider", "explained": refusals.explain(result.reason, ""),
                "provider_reason": result.reason if result.reason in {
                    "auth", "bad_request", "empty", "not_found", "no_key", "quota", "transient",
                } else "error"}
    try:
        plan = syllabus.Plan.model_validate_json(result.text)
    except ValidationError:
        return {"ok": False, "reason": "format"}
    incomplete = any(
        (task.kind == "quiz" and not task.questions) or (task.kind == "book" and len(task.chapters) < 2)
        or (task.kind == "choice" and len(task.options) < 2)
        for section in plan.sections for task in section.tasks
    )
    return _result(plan) if len(plan.sections) == weeks and not incomplete else {"ok": False, "reason": "format"}
