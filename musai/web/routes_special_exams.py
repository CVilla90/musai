"""Professor-only SEGA exam schedule and registration refresh."""

import hmac
import json
from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import update
from sqlmodel import Session, select

from musai import jobs, special_exams
from musai.automation.credentials import CredentialsMissing, resolve_for_professor
from musai.automation.sega_exams import ExamReadError, read_exams
from musai.config import settings
from musai.db import engine
from musai.models import JobRequest, Professor, ProfessorSpecialExamFilters, SegaExamSnapshot, Semester
from musai.professors import get_credential, semester_ids_with_courses
from musai.sega_periods import normalized
from musai.semesters import ensure_current_semester, semester_label, today_local
from musai.web.deps import current_professor, owned_course
from musai.web.language import current as language

router = APIRouter(tags=["special exams"])
_PRIVATE = {"Cache-Control": "private, no-store"}


def _csrf(professor_id):
    return hmac.digest(settings.session_secret.encode(), f"special-exams:{professor_id}".encode(), "sha256").hex()


def _latest(sess, owner):
    return sess.exec(select(JobRequest).where(JobRequest.kind == special_exams.KIND,
                                             JobRequest.requested_by == owner)
                     .order_by(JobRequest.id.desc()).limit(1)).first()


def _running(job):
    return bool(job and job.status in ("pending", "running") and job.created_at >
                datetime.utcnow() - timedelta(seconds=special_exams.STALE_AFTER_SECONDS))


def _filters(values):
    return {name: values.get(name, "").strip()[:150] for name in special_exams.FILTERS}


def _available_semesters(sess, professor_id, current):
    term_ids = semester_ids_with_courses(sess, professor_id) | set(sess.exec(
        select(SegaExamSnapshot.semester_id).where(SegaExamSnapshot.professor_id == professor_id)
    ))
    archive = sess.exec(select(Semester)
                        .where(Semester.id.in_(term_ids - {current.id}))
                        .order_by(Semester.starts_on.desc()))
    return {term.id: term for term in [current, *archive]}


class ExamFilterForm(BaseModel):
    csrf: str = ""
    intent: Literal["apply", "clear"] = "apply"
    semester_id: int
    subject: str = ""
    group: str = ""
    level: str = ""
    major: str = ""
    space: str = ""
    faculty: str = ""
    period: str = ""
    registrations: str = ""
    sort: str = ""


@router.post("/special-exams/filters")
def save_filters(request: Request, form: Annotated[ExamFilterForm, Form()]):
    with Session(engine) as sess:
        professor = current_professor(request, sess)
        if not hmac.compare_digest(form.csrf.encode(), _csrf(professor.id).encode()):
            raise HTTPException(403, "Reload Special Exams and try again.")
        current = ensure_current_semester(sess)
        term = _available_semesters(sess, professor.id, current).get(form.semester_id)
        if not term:
            raise HTTPException(404, "No such exam schedule.")
        filters = {} if form.intent == "clear" else _filters(form.model_dump())
        # A saved current-semester view follows the calendar into the next semester.
        view = {"semester": "" if term.id == current.id else term.name, "filters": filters}
        insert = sqlite_insert if engine.dialect.name == "sqlite" else postgresql_insert
        statement = insert(ProfessorSpecialExamFilters).values(professor_id=professor.id, **view)
        sess.execute(statement.on_conflict_do_update(index_elements=["professor_id"], set_=view))
        sess.commit()
    return RedirectResponse(special_exams.board_url(semester_id=form.semester_id, filters=filters),
                            status_code=303, headers=_PRIVATE)


@router.get("/special-exams")
def all_exams(request: Request, semester_id: int | None = None, refresh_job_id: int | None = None):
    from musai.web.app import templates

    polling = request.headers.get("HX-Request") == "true"
    with Session(engine, expire_on_commit=False) as sess:
        professor = current_professor(request, sess)
        current = ensure_current_semester(sess)
        semesters = _available_semesters(sess, professor.id, current)
        if semester_id is not None or any(name in request.query_params for name in special_exams.FILTERS):
            term = semesters.get(current.id if semester_id is None else semester_id)
            filters = _filters(request.query_params)
        else:
            saved = sess.get(ProfessorSpecialExamFilters, professor.id)
            saved_semester = saved.semester if saved else ""
            term = next((item for item in semesters.values() if item.name == saved_semester), current)
            filters = _filters(saved.filters if saved else {})
        if not term:
            raise HTTPException(404, "No such exam schedule.")
        term_id = term.id
        latest = _latest(sess, professor.email) if term_id == current.id else None
        if latest and json.loads(latest.params_json).get("semester_id") != term_id:
            latest = None
        running = _running(latest)
        if running and polling:
            return Response(status_code=204, headers=_PRIVATE)
        snapshot = sess.get(SegaExamSnapshot, (professor.id, term_id))
        exams = special_exams.records(snapshot)
        matches = special_exams.match_courses(sess, professor.id, term_id, exams)
        has_credentials = bool(get_credential(sess, professor.id, "sega"))
        csrf = _csrf(professor.id)

    exams = special_exams.prepare_rows(exams, matches)
    options = special_exams.facet_options(exams)
    for name, choices in options.items():
        selected = filters[name]
        if selected:
            filters[name] = next((value for value in choices if normalized(value) == normalized(selected)), selected)
            if filters[name] not in choices:
                choices.append(filters[name])
    results = special_exams.select_rows(exams, filters, today=today_local().isoformat())
    failed = bool(latest and latest.status == "failed" and (not snapshot or latest.id != snapshot.job_id))
    refresh_result = None
    if latest and not running and (polling or refresh_job_id == latest.id):
        refresh_result = "success" if latest.status == "done" else "failure"
    return templates.TemplateResponse(request=request, name="special_exams.html", context={
        "exams": results, "total_exams": len(exams), "registrations": sum(exam["count"] or 0 for exam in results),
        "filters": filters, "options": options,
        "current_term": term_id == current.id, "term": term, "term_label": semester_label(term.name, language(request)),
        "semesters": [(item.id, semester_label(item.name, language(request))) for item in semesters.values()],
        "running": running, "failed": failed, "refresh_result": refresh_result,
        "interrupted": bool(latest and latest.status in ("pending", "running") and not running),
        "partial": any(not exam["current"] for exam in exams),
        "has_credentials": has_credentials, "csrf": csrf,
        "page_url": special_exams.board_url(semester_id=term_id, filters=filters),
        "current_url": special_exams.board_url(semester_id=current.id),
        "checked_at": special_exams.display_checked_at(snapshot.checked_at) if snapshot else None,
    }, headers=_PRIVATE)


@router.get("/courses/{course_id}/special-exams")
def course_exams(request: Request, course_id: int):
    with Session(engine) as sess:
        _, course = owned_course(request, sess, course_id, allow_catalog=True)
        url = special_exams.course_board_url(course)
    return RedirectResponse(url, status_code=303, headers=_PRIVATE)


@router.post("/special-exams/refresh")
def refresh(request: Request, csrf: str = Form("")):
    with Session(engine, expire_on_commit=False) as sess:
        professor = current_professor(request, sess)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id).encode()):
            raise HTTPException(403, "Reload Special Exams and try again.")
        semester = ensure_current_semester(sess)
        if not get_credential(sess, professor.id, "sega"):
            return RedirectResponse("/settings?tab=passwords", status_code=303, headers=_PRIVATE)
        # Serialize refresh claims across app workers as well as repeated clicks.
        sess.execute(update(Professor).where(Professor.id == professor.id).values(id=Professor.id))
        job = _latest(sess, professor.email)
        if not _running(job):
            params = {"semester_id": semester.id}
            job = JobRequest(kind=special_exams.KIND, requested_by=professor.email, params_json=json.dumps(params))
            sess.add(job)
            sess.commit()
            professor_id, term_id = professor.id, semester.id
            try:
                jobs.launch(job.id, special_exams.KIND, owner=professor.email, params=params,
                            work=lambda job_id: _refresh(job_id, professor_id, term_id))
            except RuntimeError:
                jobs.update(job.id, status="failed", finished_at=datetime.utcnow(),
                            result={"ok": False, "diagnostics_error_code": "sega_exam_worker_unavailable"})
    return RedirectResponse(special_exams.board_url(semester_id=semester.id, filters=_filters(request.query_params),
                                                   refresh_job_id=job.id),
                            status_code=303, headers=_PRIVATE)


def _refresh(job_id, professor_id, semester_id):
    with Session(engine, expire_on_commit=False) as sess:
        professor = sess.get(Professor, professor_id)
        semester = sess.get(Semester, semester_id)
    if not professor or not semester:
        return {"ok": False, "diagnostics_error_code": "sega_exam_scope_missing"}
    try:
        identity = resolve_for_professor(professor, system="sega")
        exams = read_exams(identity, start=semester.starts_on, end=semester.ends_on,
                           on_step=lambda message: jobs.update(job_id, step=message))
    except CredentialsMissing:
        return {"ok": False, "diagnostics_error_code": "sega_credentials_missing"}
    except ExamReadError:
        return {"ok": False, "diagnostics_error_code": "sega_exam_schedule_unavailable"}
    checked_at = datetime.utcnow()
    try:
        _save_snapshot(job_id, professor_id, semester_id, exams, checked_at)
    except SQLAlchemyError:
        # Bound database parameters include rosters. Keep the exception out of job logs.
        return {"ok": False, "diagnostics_error_code": "sega_exam_snapshot_unavailable"}
    failed = sum(exam["students"] is None for exam in exams)
    return {"ok": not failed, "checked_exams": len(exams), "unavailable_rosters": failed,
            "diagnostics_error_code": "sega_exam_rosters_partial" if failed else None}


def _save_snapshot(job_id, professor_id, semester_id, exams, checked_at):
    with Session(engine) as sess:
        locked = sess.execute(update(Professor).where(Professor.id == professor_id).values(id=Professor.id)).rowcount
        if locked != 1:
            return
        snapshot = sess.get(SegaExamSnapshot, (professor_id, semester_id))
        if snapshot and snapshot.job_id >= job_id:
            return
        merged = special_exams.merge(special_exams.records(snapshot), exams, at=checked_at)
        if snapshot is None:
            snapshot = SegaExamSnapshot(professor_id=professor_id, semester_id=semester_id,
                                       job_id=job_id, checked_at=checked_at)
        snapshot.job_id = job_id
        snapshot.checked_at = checked_at
        snapshot.exams_json = json.dumps(merged, ensure_ascii=False)
        sess.add(snapshot)
        sess.commit()
