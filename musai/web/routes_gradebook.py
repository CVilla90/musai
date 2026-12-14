"""Professor-only Gradebook edits, workbook exchange and change confirmation."""

from datetime import datetime, timedelta
import hmac
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete
from sqlmodel import Session, select

from musai import i18n
from musai.db import engine
from musai.grading import gradebook_changes as changes, gradebook_prompt, gradebook_sheet, gradebook_workbook, weights
from musai.models import GradebookMark, GradebookProposal, Professor
from musai.web import activity_views
from musai.web.deps import owned_course
from musai.web.language import current

PRIVATE = {"Cache-Control": "private, no-store"}
TTL = timedelta(hours=2)


class Mark(BaseModel):
    activity: int
    matricula: str = Field(max_length=32)
    value: float | None
    expected: tuple[float | None, int | None]


class MarkBatch(BaseModel):
    csrf: str = Field(max_length=100)
    marks: list[Mark] = Field(max_length=1000)


def _scope(request, sess, course_id, token=None):
    professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    if token is not None and not hmac.compare_digest(
            token.encode(), activity_views.csrf(professor.id, course.id, "gradebook").encode()):
        raise HTTPException(403, "Reload the Gradebook and try again.")
    return professor, course


def _check_owner(request: Request, course_id: int):
    with Session(engine) as sess:
        _scope(request, sess, course_id)


router = APIRouter(prefix="/courses/{course_id}", dependencies=[Depends(_check_owner)])


def _message(request, exc):
    return i18n.translate(exc.args[0], current(request), limit=exc.args[1] if len(exc.args) > 1 else 100)


def _page(request, sess, professor, course, *, plan=None, token="", error="", status=200, upload=False):
    from musai.web.app import templates

    _, periods, _ = changes.course_data(sess, course)
    return templates.TemplateResponse(request=request, name="gradebook_review.html", context={
        "course": course, "plan": plan, "token": token, "error": error, "upload": upload,
        "csrf": activity_views.csrf(professor.id, course.id, "gradebook"),
        "periods": periods, "categories": weights.labels_for(weights.settings_for(sess, course.id)),
    }, status_code=status, headers=PRIVATE)


@router.get("/grades/download.xlsx")
def download(request: Request, course_id: int, view: str = "summary"):
    with Session(engine) as sess:
        _, course = _scope(request, sess, course_id)
        activities, periods, _ = changes.course_data(sess, course)
        sheet = gradebook_sheet.build_sheet(sess, course, partials=list(periods.values()),
                                           activities=list(activities.values()), view="summary" if view == "notes" else view)
        selected = gradebook_sheet.filter_sheet(sheet, course.id, request.query_params)
        try:
            body = gradebook_workbook.export(sess, course, sheet, selected,
                                            lambda label: i18n.translate(label, current(request)))
        except changes.InvalidChange as exc:
            raise HTTPException(422, _message(request, exc)) from None
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={**PRIVATE, "Content-Disposition": f'attachment; filename="MUS-AI-Gradebook-{course_id}.xlsx"'})


@router.post("/grades/marks")
def save_marks(request: Request, course_id: int, batch: MarkBatch):
    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id, batch.csrf)
        changes.lock_course(sess, course)
        try:
            plan = changes.prepare(sess, course, marks=[mark.model_dump(mode="json") for mark in batch.marks])
            changes.apply(sess, professor, course, plan, "gradebook")
            sess.commit()
        except changes.InvalidChange as exc:
            return JSONResponse({"detail": _message(request, exc)}, status_code=409, headers=PRIVATE)
    return JSONResponse({"saved": len(plan["marks"])}, headers=PRIVATE)


@router.get("/grades/marks/{activity_id}/{matricula}")
def history(request: Request, course_id: int, activity_id: int, matricula: str):
    with Session(engine) as sess:
        _, course = _scope(request, sess, course_id)
        activities, periods, roster = changes.course_data(sess, course)
        activity, student = activities.get(activity_id), roster.get(matricula)
        if activity is None or student is None:
            raise HTTPException(404)
        if activity.partial_id in periods:
            from musai.sega_periods import is_special_period
            if (is_special_period(periods[activity.partial_id].sega_evaluacion)
                    and matricula not in changes.eligible_special(sess, course, periods).get(activity.partial_id, ())):
                raise HTTPException(404)
        rows = sess.exec(select(GradebookMark, Professor.full_name).join(
            Professor, Professor.id == GradebookMark.professor_id).where(
            GradebookMark.activity_id == activity_id, GradebookMark.student_id == student.id
        ).order_by(GradebookMark.id.desc()).limit(100))
        return JSONResponse([{"previous": row.previous, "value": row.value, "origin": row.origin, "author": name,
                              "at": row.recorded_at.isoformat(timespec="seconds") + "Z"} for row, name in rows],
                            headers=PRIVATE)


@router.post("/activities/outside-moodle")
def create_activity(request: Request, course_id: int, name: str = Form(..., max_length=180),
                    period: int = Form(...), category: str = Form(..., max_length=75),
                    activity_id: int | None = Form(None),
                    weight: str = Form("", max_length=12), bonus: str = Form("", max_length=12),
                    csrf: str = Form(..., max_length=100)):
    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id, csrf)
        changes.lock_course(sess, course)
        try:
            plan = changes.prepare(sess, course, items=[{"ref": activity_id if activity_id is not None else "new-activity",
                                                         "name": name, "period": period,
                                                         "category": category, "weight": weight, "bonus": bonus}])
            changes.apply(sess, professor, course, plan, "gradebook")
            sess.commit()
        except changes.InvalidChange as exc:
            return _page(request, sess, professor, course, error=_message(request, exc), status=422)
    return RedirectResponse(f"/courses/{course_id}/activities?saved=activity", status_code=303)


def _propose(request, sess, professor, course, raw, origin):
    try:
        plan = changes.prepare(sess, course, **raw)
    except changes.InvalidChange as exc:
        return _page(request, sess, professor, course, error=_message(request, exc), status=422)
    if not any(plan.values()):
        return _page(request, sess, professor, course, plan=plan)
    token = uuid4().hex
    sess.execute(delete(GradebookProposal).where(GradebookProposal.course_id == course.id,
                                                GradebookProposal.created_at < datetime.utcnow() - TTL))
    sess.add(GradebookProposal(token=token, course_id=course.id, payload={"origin": origin, "plan": plan}))
    sess.commit()
    return RedirectResponse(f"/courses/{course.id}/grades/review/{token}", status_code=303)


def prompt_proposal(request, sess, professor, course, prompt):
    activities, _, roster = changes.course_data(sess, course)
    try:
        raw = gradebook_prompt.parse(prompt, course, activities, roster)
    except changes.InvalidChange as exc:
        return _page(request, sess, professor, course, error=_message(request, exc), status=422)
    return _propose(request, sess, professor, course, raw, "assistant")


@router.get("/grades/upload")
def upload_page(request: Request, course_id: int):
    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id)
        return _page(request, sess, professor, course, upload=True)


@router.post("/grades/upload")
def upload(request: Request, course_id: int, csrf: str = Form(..., max_length=100), workbook: UploadFile = File(...)):
    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id, csrf)
        try:
            if not (workbook.filename or "").casefold().endswith(".xlsx"):
                raise changes.InvalidChange("Choose a Gradebook Excel workbook downloaded from MUS+AI.")
            data = workbook.file.read(gradebook_workbook.MAX_FILE + 1)
            if len(data) > gradebook_workbook.MAX_FILE:
                raise changes.InvalidChange("This workbook is too large.")
            raw = gradebook_workbook.changes(data, course)
        except changes.InvalidChange as exc:
            return _page(request, sess, professor, course, error=_message(request, exc), status=422, upload=True)
        return _propose(request, sess, professor, course, raw, "workbook")


def _proposal(sess, course, token):
    proposal = sess.get(GradebookProposal, token) if len(token) == 32 else None
    if (proposal is None or proposal.course_id != course.id or "plan" not in proposal.payload
            or proposal.created_at < datetime.utcnow() - TTL):
        raise HTTPException(404, "This Gradebook proposal has expired or was already saved.")
    return proposal


@router.get("/grades/review/{token}")
def review(request: Request, course_id: int, token: str):
    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id)
        proposal = _proposal(sess, course, token)
        return _page(request, sess, professor, course, plan=proposal.payload["plan"], token=token)


@router.post("/grades/review/{token}")
def confirm(request: Request, course_id: int, token: str, csrf: str = Form(..., max_length=100),
            discard: bool = Form(False)):
    with Session(engine) as sess:
        professor, course = _scope(request, sess, course_id, csrf)
        changes.lock_course(sess, course)
        proposal = _proposal(sess, course, token)
        if discard:
            sess.delete(proposal)
            sess.commit()
            return RedirectResponse(f"/courses/{course_id}/workspace/content", status_code=303)
        try:
            plan = changes.prepare(sess, course, **proposal.payload["plan"])
            changes.apply(sess, professor, course, plan, proposal.payload["origin"])
        except changes.InvalidChange as exc:
            sess.rollback()
            return _page(request, sess, professor, course, error=_message(request, exc), status=409)
        sess.delete(proposal)
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/grades?view=detailed&saved=gradebook", status_code=303)
