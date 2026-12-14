"""Set up a course's grading categories and their percentages per period."""

from collections import Counter
from decimal import Decimal, DecimalException
import hmac
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import update
from sqlmodel import Session, select

from musai.audit import log as audit_log
from musai.db import engine
from musai.grading import weights
from musai.models import Activity, Course, Partial
from musai.sega_periods import SPECIAL_PERIODS, evaluation_label, is_special_period
from musai.web import activity_views
from musai.web.app import templates
from musai.web.deps import owned_course

router = APIRouter(prefix="/courses")


def _periods(sess, course_id):
    partials = list(sess.exec(select(Partial).where(Partial.course_id == course_id).order_by(Partial.id)))
    ordinary = {str(partial.id): partial for partial in partials if not is_special_period(partial.sega_evaluacion)}
    special = {evaluation_label(partial.sega_evaluacion): partial for partial in reversed(partials)}
    return ordinary | {period: special.get(period) for period in SPECIAL_PERIODS}


def _render(request, sess, professor, course, selected, *, error="", status_code=200):
    periods = _periods(sess, course.id)
    selected = selected or next(iter(periods))
    if selected not in periods:
        selected = next((key for key, partial in periods.items()
                         if partial and str(partial.id) == selected), selected)
    if selected not in periods:
        raise HTTPException(404, "No such grading period in this course.")
    partial = periods[selected]
    setup = weights.settings_for(sess, course.id)
    mapped = list(sess.exec(select(Activity).where(Activity.course_id == course.id,
                                                  Activity.partial_id == partial.id))) if partial else []
    plan = weights.for_period(setup, partial, mapped, sess)
    configured = setup.periods.get(str(partial.id), {}) if partial else {}
    values = {key: value * 100 for key, value in plan.shares.items()} if plan.legacy else {
        key: value / 100 for key, value in configured.items()
    }
    inherited = {weights.legacy_key(activity.category) for activity in mapped}
    labels = {key: name for key, name in weights.BUILTIN.items() if key in values or key in inherited}
    labels.update(setup.categories)
    counts = plan.counts(mapped)
    mapped_categories = Counter(activity.category for activity in mapped)
    counts.update({key: mapped_categories[key] for key in setup.categories if key not in plan.shares})
    return templates.TemplateResponse(request=request, name="course_weights.html", context={
        "course": course, "periods": periods, "selected_period": selected,
        "category_rows": labels, "values": values,
        "counts": counts, "default_pct": plan.shares.get(weights.DEFAULT, 0) * 100,
        "assigned_pct": sum(values.values()), "legacy_forum": "exam" in plan.shares
        and "forum" not in plan.shares and any(activity.category == "forum" for activity in mapped),
        "csrf": activity_views.csrf(professor.id, course.id, "weights"),
        "saved": request.query_params.get("saved"), "error": error,
    }, status_code=status_code, headers={"Cache-Control": "private, no-store"})


@router.get("/{course_id}/weights", response_class=HTMLResponse)
def page(request: Request, course_id: int, period: str = ""):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        return _render(request, sess, professor, course, period)


def _destination(course_id, period, saved):
    return RedirectResponse(f"/courses/{course_id}/weights?{urlencode({'period': period, 'saved': saved})}",
                            status_code=303)


def _lock_course(sess, professor, course, csrf):
    expected = activity_views.csrf(professor.id, course.id, "weights")
    if not hmac.compare_digest(csrf.encode(), expected.encode()):
        raise HTTPException(403, "Reload Weights and try again.")
    sess.execute(update(Course).where(Course.id == course.id).values(id=Course.id))


@router.post("/{course_id}/weights/categories")
def create_category(request: Request, course_id: int, period: str = Form(""),
                    name: str = Form(""), csrf: str = Form("")):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        _lock_course(sess, professor, course, csrf)
        if period and period not in _periods(sess, course_id):
            raise HTTPException(404, "No such grading period in this course.")
        setup = weights.settings_for(sess, course_id)
        name = " ".join(name.split())
        reserved = {"default", "sin categoría", "predeterminada", "unassigned", "sin asignar"}
        if not name or len(name) > 70:
            return _render(request, sess, professor, course, period,
                           error="name_length", status_code=422)
        if name.casefold() in reserved | {label.casefold() for label in setup.categories.values()}:
            return _render(request, sess, professor, course, period,
                           error="name_taken", status_code=422)
        setup.categories = {**setup.categories, f"category-{uuid4().hex}": name}
        sess.add(setup)
        audit_log(sess, "grade_category_created", actor=professor.email, target=f"course:{course_id}",
                  env=course.moodle_env, dry_run=False)
        sess.commit()
    return _destination(course_id, period, "category")


def _percentages(form, allowed):
    shares = {}
    message = "percentage"
    for field, value in form.multi_items():
        if not field.startswith("weight_"):
            continue
        key = field.removeprefix("weight_")
        if key not in allowed or len(form.getlist(field)) != 1:
            raise ValueError("category")
        if not isinstance(value, str) or len(value) > 16:
            raise ValueError(message)
        if not value.strip():
            continue
        try:
            points = Decimal(value) * 100
            if not points.is_finite() or points < 0 or points > weights.TOTAL or points != int(points):
                raise ValueError(message)
        except DecimalException:
            raise ValueError(message) from None
        shares[key] = int(points)
    if sum(shares.values()) > weights.TOTAL:
        raise ValueError("total")
    return shares


@router.post("/{course_id}/weights")
async def save_weights(request: Request, course_id: int, period: str = Form(""), csrf: str = Form("")):
    form = await request.form()
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        _lock_course(sess, professor, course, csrf)
        periods = _periods(sess, course.id)
        if period not in periods:
            raise HTTPException(404, "No such grading period in this course.")
        setup = weights.settings_for(sess, course_id)
        try:
            shares = _percentages(form, set(weights.BUILTIN) | set(setup.categories))
        except ValueError as exc:
            return _render(request, sess, professor, course, period, error=str(exc), status_code=422)
        partial = periods[period]
        if partial is None:
            partial = Partial(course_id=course.id, name=period, sega_evaluacion=period,
                              weight_general=0, weight_special=0, weight_exam=1)
            sess.add(partial)
            sess.flush()
        before = setup.periods
        setup.periods = {**setup.periods, str(partial.id): shares}
        mapped = list(sess.exec(select(Activity).where(Activity.course_id == course.id,
                                                       Activity.partial_id == partial.id)))
        if weights.for_period(setup, partial, mapped, sess).has_overallocated_category(mapped):
            setup.periods = before
            return _render(request, sess, professor, course, period, error="activity_share", status_code=422)
        sess.add(setup)
        audit_log(sess, "grade_weights_saved", actor=professor.email,
                  target=f"course:{course_id} partial:{partial.id}",
                  env=course.moodle_env, dry_run=False, detail={"percentages": shares})
        sess.commit()
    return _destination(course_id, period, "weights")
