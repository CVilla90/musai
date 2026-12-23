"""Partial-grade routes — compute, curve/override, review, and SEGA dry-run."""

from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup
from sqlmodel import Session, select

from musai.db import engine
from musai.models import (
    Course, Partial, Activity, Grade, Student, Enrollment, PartialGrade
)
from musai.grading import freshness, gradebook_changes, passing, weights
from musai.grading.engine import ActivityResult, one_decimal, pct_to_10
from musai.grading.curve import square_root, STANDARD, PROTOCOL_LABELS
from musai.sega_periods import is_special_period
from musai.audit import log as audit_log
from musai.web.app import templates
from musai.web.deps import my_course
from musai.web.language import current


def _actor(request: Request) -> str:
    """The signed-in professor, for the audit rows this module writes (task 07)."""
    from musai.web.auth import current_user

    return (current_user(request) or {}).get("email") or "system"

router = APIRouter(prefix="/courses")


def _owned_partial(sess: Session, course: Course, partial_id: int) -> Partial:
    """The partial, only if it belongs to THIS course.

    🔴 Scoping the course is not enough on a two-id route. `/courses/<mine>/partial/<theirs>/
    curve/clear` deleted every curve on `PartialGrade.partial_id == theirs` — the course check
    passed, and the partial id was never compared to it. Both ids have to be checked, or the
    one that is checked is only a decoration on the one that is not.
    """
    partial = sess.get(Partial, partial_id)
    if partial is None or partial.course_id != course.id:
        raise HTTPException(404, "No such partial.")
    if is_special_period(partial.sega_evaluacion):
        raise HTTPException(409, "Review the registered students for this period in Special Exams.")
    return partial


def _auto_final(computed: float) -> float:
    """The standard (square-root) curved value for one computed grade."""
    return square_root([computed])[0]


def _final_for(mode: str, computed: float, stored_final: float | None) -> float:
    """Resolve the SEGA-bound grade from the curve mode (auto tracks the live computed)."""
    if mode == "auto":
        return _auto_final(computed)
    if mode == "manual" and stored_final is not None:
        return stored_final
    return computed


def _compute_for_course(sess: Session, course: Course, partial: Partial) -> list[dict]:
    """Per-student rows: exact computed grade + the curved/overridden final."""
    enrollments = sess.exec(
        select(Enrollment).where(Enrollment.course_id == course.id)
    ).all()
    activities = sess.exec(
        select(Activity).where(Activity.course_id == course.id, Activity.partial_id == partial.id)
    ).all()
    activity_ids = [a.id for a in activities]
    plan = weights.for_period(weights.settings_for(sess, course.id), partial, activities, sess)
    binding = plan.binding(activities)
    imported, edits = gradebook_changes.grade_state(sess, activity_ids)
    coefficients = plan.coefficients(activities)

    rows = []
    for enr in enrollments:
        student = sess.get(Student, enr.student_id)
        if not student:
            continue
        results = [
            ActivityResult(
                activity_id=act.id, category=act.category, name=act.name,
                value_pct=gradebook_changes.current(imported, edits, student.id, act.id)[0],
            )
            for act in activities
        ]
        total_pct, components, breakdown = plan.breakdown(results, binding=binding)
        grade_10 = pct_to_10(total_pct) if total_pct is not None else None

        existing = sess.exec(
            select(PartialGrade).where(
                PartialGrade.student_id == student.id,
                PartialGrade.partial_id == partial.id,
            )
        ).first()
        mode = existing.curve_mode if existing else "none"
        extra = (existing.extra_points or 0.0) if existing else 0.0
        bonus = plan.earned_bonus(results)
        if grade_10 is not None:
            curve_base = _final_for(mode, grade_10, existing.final_value_0_10 if existing else None)
            final_10 = one_decimal(max(0.0, min(10.0, curve_base + extra + bonus)))
        else:
            curve_base = final_10 = None

        rows.append({
            "student": student,
            "total_pct": round(total_pct, 2) if total_pct is not None else None,
            "grade_10": grade_10,
            "curve_base": curve_base,
            "extra": extra,
            "bonus": bonus,  # earned bonus points: final = cap(curve_base + extra + bonus)
            "saved_exact": existing.value_0_10 if existing else None,
            "extra_note": existing.extra_note if existing else None,
            "final_10": final_10,
            "curve_mode": mode,
            "curve_note": existing.curve_note if existing else None,
            "components": components,
            "breakdown": breakdown,
            # Override and extra credit edit the saved row: none until the partial is recomputed (Codex, December 19).
            "editable": existing is not None,
            "has_marks": any(result.value_pct is not None and coefficients[result.activity_id] for result in results),
            "sega_status": existing.sega_status if existing and freshness.matches(existing, binding, grade_10, bonus) else "none",
        })

    rows.sort(key=lambda r: r["student"].full_name)
    return rows


#: Why an override or extra-credit save was refused; the page names it (`?refused=`).
REFUSED = ("recompute", "invalid")


def _number(text: str) -> float | None:
    """A mark from 0 to 10 (comma or point), rounded to one decimal; None for anything else."""
    import math

    try:
        value = float(text.replace(",", "."))
    except ValueError:
        return None
    return max(0.0, min(10.0, one_decimal(value))) if math.isfinite(value) else None


def _refused(course_id: int, partial_id: int, why: str) -> RedirectResponse:
    return RedirectResponse(f"/courses/{course_id}/partial/{partial_id}?refused={why}", status_code=303)


@router.get("/{course_id}/partial/{partial_id}", response_class=HTMLResponse)
def partial_view(request: Request, course_id: int, partial_id: int, refused: str = ""):
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        partial = _owned_partial(sess, course, partial_id)

        rows = _compute_for_course(sess, course, partial)
        mapped = list(sess.exec(
            select(Activity).where(
                Activity.course_id == course_id, Activity.partial_id == partial_id,
            )
        ).all())
        setup = weights.settings_for(sess, course.id)
        plan = weights.for_period(setup, partial, mapped, sess)
        gaps = [Markup(freshness.say(gap, current(request))) for gap in freshness.gaps(sess, partial)]
        pass_mark = passing.mark(sess, course)

    n_auto = sum(1 for r in rows if r["curve_mode"] == "auto")
    n_manual = sum(1 for r in rows if r["curve_mode"] == "manual")
    n_extra = sum(1 for r in rows if r["extra"])
    n_pass = sum(1 for r in rows if r["final_10"] is not None and r["final_10"] >= pass_mark)
    graded = [r for r in rows if r["final_10"] is not None]
    return templates.TemplateResponse(request, "partial_grades.html", {
        "request": request,
        "course": course,
        "partial": partial,
        "rows": rows,
        "mapped_count": len(mapped),
        "gaps": gaps,
        "shares": plan.shares,
        "category_names": weights.labels_for(setup),
        "curve_label": PROTOCOL_LABELS[STANDARD],
        "n_auto": n_auto,
        "n_manual": n_manual,
        "n_curved": n_auto + n_manual,
        "n_extra": n_extra,
        "n_pass": n_pass,
        "pass_mark": pass_mark,
        "n_graded": len(graded),
        "n_editable": sum(1 for r in rows if r["editable"]),
        "refused": refused if refused in REFUSED else "",
    })


def _persist(sess: Session, course: Course, partial: Partial, *, mode_setter,
             student_ids=None, skip_unmarked=False) -> int:
    """Recompute + persist PartialGrade rows; `mode_setter(pg, computed)` adjusts curve."""
    rows = _compute_for_course(sess, course, partial)
    n = 0
    for row in rows:
        student = row["student"]
        if student_ids is not None and student.id not in student_ids:
            continue
        pg = sess.exec(
            select(PartialGrade).where(
                PartialGrade.student_id == student.id,
                PartialGrade.partial_id == partial.id,
            )
        ).first()
        if row["grade_10"] is None or (skip_unmarked and not row["has_marks"]):
            if skip_unmarked and pg:
                pg.components_json = '{"weight_binding":"gradebook-missing"}'
                pg.sega_status = "none"
                pg.uploaded_at = None
            continue
        if pg is None:
            pg = PartialGrade(student_id=student.id, partial_id=partial.id,
                              value_0_10=row["grade_10"])
            sess.add(pg)
        previous = pg.sega_value
        was_missing = pg.components_json == '{"weight_binding":"gradebook-missing"}'
        pg.value_0_10 = row["grade_10"]
        pg.components_json = row["breakdown"]
        pg.computed_at = datetime.utcnow()
        mode_setter(pg, row["grade_10"])
        if was_missing or pg.sega_value != previous:
            pg.sega_status = "none"
            pg.uploaded_at = None
        n += 1
    return n


def _preserve_curve(pg, computed):
    if pg.curve_mode == "auto":
        pg.final_value_0_10 = _auto_final(computed)
    elif pg.curve_mode == "none":
        pg.final_value_0_10 = None


@router.post("/{course_id}/partial/{partial_id}/compute", response_class=RedirectResponse)
def compute_and_save(request: Request, course_id: int, partial_id: int):
    """(Re-)compute exact grades; keep each row's existing curve mode in sync."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        partial = _owned_partial(sess, course, partial_id)
        compute(sess, course, partial, actor=_actor(request))
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/partial/{partial_id}", status_code=303)


# ── the edits, shared by the page and the Course Assistant (task 23 step 5) ─────
# Each writes MUS+AI rows and its audit row; the caller commits. Moodle and SEGA stay as they are.

def compute(sess: Session, course: Course, partial: Partial, *, actor: str) -> int:
    """(Re-)compute exact grades; keep each row's existing curve mode in sync."""
    n = _persist(sess, course, partial, mode_setter=_preserve_curve)
    audit_log(sess, "compute_partial", actor=actor, target=f"course:{course.id} partial:{partial.id}",
              env=course.moodle_env, dry_run=False, detail={"students": n})
    return n


def curve_auto(sess: Session, course: Course, partial: Partial, *, actor: str) -> int:
    """Apply the standard (square-root) curve to every non-manual row."""
    def setter(pg: PartialGrade, computed: float):
        if pg.curve_mode != "manual":
            pg.curve_mode = "auto"
            pg.final_value_0_10 = _auto_final(computed)
            pg.curve_note = f"{PROTOCOL_LABELS[STANDARD]} (auto)"

    n = _persist(sess, course, partial, mode_setter=setter)
    audit_log(sess, "curve_auto", actor=actor, target=f"course:{course.id} partial:{partial.id}",
              env=course.moodle_env, dry_run=False, detail={"protocol": STANDARD, "students": n})
    return n


def curve_clear(sess: Session, course: Course, partial: Partial, *, actor: str) -> int:
    """Discard ALL curves/overrides — every row back to the exact grade."""
    pgs = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == partial.id)).all()
    for pg in pgs:
        previous = pg.sega_value
        pg.curve_mode = "none"
        pg.final_value_0_10 = None
        pg.curve_note = None
        _sega_changed(pg, previous)
        sess.add(pg)
    audit_log(sess, "curve_clear", actor=actor, target=f"course:{course.id} partial:{partial.id}",
              env=course.moodle_env, dry_run=False, detail={"students": len(pgs)})
    return len(pgs)


def _sega_changed(pg: PartialGrade, previous: float) -> None:
    """A grade that changed since its SEGA check or save needs a new check, as a recompute already does.

    Without this, a grade set by hand after a live dry run still read "dry_run_ok", and the SEGA writer
    would have taken a value no check had seen."""
    if pg.sega_value != previous:
        pg.sega_status = "none"


def saved_row(sess: Session, partial_id: int, student_id: int) -> PartialGrade | None:
    return sess.exec(select(PartialGrade).where(
        PartialGrade.student_id == student_id, PartialGrade.partial_id == partial_id)).first()


def override(sess: Session, course: Course, partial_id: int, student_id: int, final: float | None, reason: str, *,
             actor: str) -> str:
    """One student's manual grade, or back to the exact grade when `final` is None. "" or "recompute"."""
    pg = saved_row(sess, partial_id, student_id)
    if pg is None:
        return "recompute"
    previous = pg.sega_value
    if final is None:
        pg.curve_mode, pg.final_value_0_10, pg.curve_note = "none", None, None
    else:
        pg.curve_mode, pg.final_value_0_10 = "manual", final
        pg.curve_note = reason.strip() or "Manual override"
    _sega_changed(pg, previous)
    sess.add(pg)
    audit_log(sess, "curve_override", actor=actor, target=f"student:{student_id} partial:{partial_id}",
              env=course.moodle_env, dry_run=False, detail={"final": pg.final_value_0_10, "reason": pg.curve_note})
    return ""


def extra_credit(sess: Session, course: Course, partial_id: int, student_id: int, points: float, reason: str, *,
                 actor: str) -> str:
    """One student's additive extra credit; 0 clears it. "" or "recompute"."""
    pg = saved_row(sess, partial_id, student_id)
    if pg is None:
        return "recompute"
    previous = pg.sega_value
    pg.extra_points = points
    pg.extra_note = (reason.strip() or "Extra credit") if points else None
    _sega_changed(pg, previous)
    sess.add(pg)
    audit_log(sess, "extra_credit", actor=actor, target=f"student:{student_id} partial:{partial_id}",
              env=course.moodle_env, dry_run=False, detail={"extra": points, "reason": pg.extra_note})
    return ""


@router.post("/{course_id}/partial/{partial_id}/curve/auto", response_class=RedirectResponse)
def apply_auto_curve(request: Request, course_id: int, partial_id: int):
    """Apply the standard (square-root) curve to every non-manual row."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        partial = _owned_partial(sess, course, partial_id)
        curve_auto(sess, course, partial, actor=_actor(request))
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/partial/{partial_id}", status_code=303)


@router.post("/{course_id}/partial/{partial_id}/curve/clear", response_class=RedirectResponse)
def clear_curve(request: Request, course_id: int, partial_id: int):
    """Discard ALL curves/overrides — every row back to the exact grade."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        partial = _owned_partial(sess, course, partial_id)
        curve_clear(sess, course, partial, actor=_actor(request))
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/partial/{partial_id}", status_code=303)


@router.post("/{course_id}/partial/{partial_id}/override", response_class=RedirectResponse)
def set_override(request: Request, course_id: int, partial_id: int,
                 student_id: int = Form(...), final: str = Form(""), reason: str = Form("")):
    """Per-student manual override (or clear, when `final` is blank)."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        _owned_partial(sess, course, partial_id)
        value = None
        if final.strip():
            value = _number(final)
            if value is None:
                return _refused(course_id, partial_id, "invalid")
        refused = override(sess, course, partial_id, student_id, value, reason, actor=_actor(request))
        if refused:
            return _refused(course_id, partial_id, refused)
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/partial/{partial_id}", status_code=303)


@router.post("/{course_id}/partial/{partial_id}/extra", response_class=RedirectResponse)
def set_extra(request: Request, course_id: int, partial_id: int,
              student_id: int = Form(...), extra: str = Form(""), reason: str = Form("")):
    """Per-student additive extra-credit (e.g. cultural participation). Blank/0 clears it."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        _owned_partial(sess, course, partial_id)
        points = _number(extra) if extra.strip() else 0.0
        if points is None:
            # A typo used to clear the student's extra credit; now it saves nothing.
            return _refused(course_id, partial_id, "invalid")
        refused = extra_credit(sess, course, partial_id, student_id, points, reason, actor=_actor(request))
        if refused:
            return _refused(course_id, partial_id, refused)
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/partial/{partial_id}", status_code=303)


@router.get("/{course_id}/partial/{partial_id}/dryrun", response_class=HTMLResponse)
def sega_dryrun(request: Request, course_id: int, partial_id: int):
    """Show the SEGA dry-run diff: the curved/final grades that would be uploaded."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        partial = _owned_partial(sess, course, partial_id)

        pg_rows = sess.exec(
            select(PartialGrade).where(PartialGrade.partial_id == partial_id)
        ).all()
        outdated = freshness.outdated(sess, partial)
        results = []
        for pg in pg_rows:
            if pg.student_id in outdated:
                continue
            student = sess.get(Student, pg.student_id)
            results.append({
                "matricula": student.matricula if student else "?",
                "name": student.full_name if student else "?",
                "computed": pg.value_0_10,
                "grade_10": pg.sega_value,            # what actually uploads (curve + extra)
                "curve_mode": pg.curve_mode,
                "curve_note": pg.curve_note,
                "extra": pg.extra_points or 0.0,
                "extra_note": pg.extra_note,
                "sega_status": pg.sega_status,
            })
        results.sort(key=lambda r: r["name"])

        audit_log(sess, "sega_dryrun", actor=_actor(request),
                  target=f"course:{course_id} partial:{partial_id}",
                  env=course.moodle_env, dry_run=True, detail={"students": len(results)})
        sess.commit()

    return templates.TemplateResponse(request, "sega_dryrun.html", {
        "request": request,
        "course": course,
        "partial": partial,
        "results": results,
        "needs_recompute": len(results) != len(pg_rows),
    })
