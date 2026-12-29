"""Read-only data model for the experimental all-course grade matrix.

The matrix is deliberately assembled outside the route and the template.  It gives the
browser one honest snapshot of the same raw grades and weights used by the grading engine,
without adding a second calculation system or a write path disguised as a spreadsheet.
"""

from __future__ import annotations

from datetime import datetime

from sqlmodel import Session, select

from musai.grading import freshness, gradebook_changes, weights
from musai.grading.engine import ActivityResult, one_decimal, pct_to_10
from musai.models import Activity, Course, Enrollment, Partial, PartialGrade, Student
from musai.sega_periods import is_special_period
from musai.semesters import campus_time


COURSE_WEIGHTS = (0.30, 0.30, 0.40)
CATEGORY_ORDER = {"general": 0, "special": 1, "exam": 2, "forum": 2}


def _newer(current, candidate, field: str):
    """Return the newest duplicate row if an old import left more than one behind."""
    if current is None:
        return candidate
    return candidate if getattr(candidate, field) >= getattr(current, field) else current


def _student_email(matricula: str) -> str | None:
    """The UACH course-account convention documented on :class:`Student`."""
    clean = matricula.strip()
    return f"a{clean}@uach.mx" if clean.isdigit() else None


def _recorded_label(at: datetime | None, lang: str) -> str | None:
    """On the campus clock. Deliberately called "recorded", not "graded"."""
    if at is None:
        return None
    from musai.web.format import day_month

    at = campus_time(at)
    return f"{day_month(at, lang)} {at:%Y · %H:%M}"


def build_grade_matrix(sess: Session, course: Course, *, partials=None, activities=None, lang: str = "en") -> dict:
    """Build the complete read-only snapshot consumed by ``course_grade_matrix.html``.

    Activity edits in that page are browser-local previews.  This function therefore has no
    mutation branch at all: even a future template regression cannot make it write by changing
    a form action.
    """
    if partials is None:
        partials = sess.exec(select(Partial).where(Partial.course_id == course.id).order_by(Partial.id))
    partials = [partial for partial in partials if not is_special_period(partial.sega_evaluacion)]
    if activities is None:
        activities = sess.exec(select(Activity).where(Activity.course_id == course.id)).all()
    activities = list(activities)
    activities.sort(key=lambda a: (
        next((i for i, p in enumerate(partials) if p.id == a.partial_id), 999),
        CATEGORY_ORDER.get(a.category, 99), a.name.casefold(),
    ))
    students = list(sess.exec(
        select(Student)
        .join(Enrollment, Enrollment.student_id == Student.id)
        .where(Enrollment.course_id == course.id)
        .order_by(Student.full_name, Student.matricula)
    ).all())

    partial_ids = {partial.id for partial in partials}
    activity_ids = [a.id for a in activities if a.id is not None and a.partial_id in partial_ids]
    grades, edits = gradebook_changes.grade_state(sess, activity_ids)
    latest_recorded = {}
    for grade in grades.values():
        latest_recorded[grade.activity_id] = max(
            latest_recorded.get(grade.activity_id, grade.graded_at), grade.graded_at)

    raw_partial_grades = list(sess.exec(
        select(PartialGrade).where(PartialGrade.partial_id.in_(partial_ids))
    ).all()) if partial_ids else []
    partial_grades: dict[tuple[int, int], PartialGrade] = {}
    for grade in raw_partial_grades:
        key = (grade.student_id, grade.partial_id)
        partial_grades[key] = _newer(partial_grades.get(key), grade, "computed_at")

    setup = weights.settings_for(sess, course.id)
    category_names = weights.labels_for(setup)
    partial_blocks = []
    for index, partial in enumerate(partials):
        mapped = [a for a in activities if a.partial_id == partial.id]
        plan = weights.for_period(setup, partial, mapped, sess)
        bucket_counts = plan.counts(mapped)
        coefficients = plan.coefficients(mapped)
        activity_rows = []
        for activity in mapped:
            bucket = plan.bucket(activity.category)
            effective_weight = coefficients[activity.id]
            recorded_at = latest_recorded.get(activity.id)
            activity_rows.append({
                "activity": activity,
                "bucket": bucket,
                "category_label": category_names.get(activity.category, category_names[weights.DEFAULT]),
                "effective_weight_pct": effective_weight * 100,
                "bonus_points": plan.bonus(activity),
                "last_recorded_at": recorded_at,
                "last_recorded_label": _recorded_label(recorded_at, lang),
            })
        partial_blocks.append({
            "partial": partial,
            # SEGA may call the third evaluation Ordinario.  The professor-facing grade period
            # is Parcial 3; keep that display concern out of the stored integration mapping.
            "display_name": "Partial 3" if index == 2 else partial.name,
            "index": index,
            "course_weight": COURSE_WEIGHTS[index] if index < len(COURSE_WEIGHTS) else None,
            "activities": activity_rows,
            "bucket_counts": bucket_counts,
            "weights": plan.shares,
            "plan": plan,
            "binding": plan.binding(mapped) if mapped or str(partial.id) in setup.periods else None,
        })

    rows = []
    for student in students:
        row_partials = []
        for block in partial_blocks:
            partial = block["partial"]
            cells = []
            results = []
            for activity_row in block["activities"]:
                activity = activity_row["activity"]
                grade = grades.get((student.id, activity.id))
                value, revision = gradebook_changes.current(grades, edits, student.id, activity.id)
                cells.append({
                    "activity": activity,
                    "bucket": activity_row["bucket"],
                    "grade": grade,
                    "value": value, "revision": revision,
                    "recorded_label": _recorded_label(grade.graded_at, lang) if grade else None,
                })
                results.append(ActivityResult(
                    activity_id=activity.id,
                    category=activity.category,
                    name=activity.name,
                    value_pct=value,
                ))
            total_pct, components, _ = block["plan"].breakdown(results)
            exact = pct_to_10(total_pct) if total_pct is not None else None
            persisted = partial_grades.get((student.id, partial.id))
            bonus = block["plan"].earned_bonus(results)
            current = persisted is not None and freshness.matches(persisted, block["binding"], exact, bonus)
            final = persisted.sega_value if current else (
                one_decimal(min(10.0, exact + bonus)) if exact is not None else None)
            row_partials.append({
                "partial": partial,
                "cells": cells,
                "components": components,
                "exact": exact,
                "final": final,
                "saved": current,
                "adjusted": bool(current and exact is not None and final != exact),
                "adjustment": persisted,
                "needs_recompute": persisted is not None and not current,
            })

        first_three = [p["final"] for p in row_partials[:3]]
        course_final = None
        if len(first_three) == 3 and all(value is not None for value in first_three):
            course_final = one_decimal(sum(
                value * weight for value, weight in zip(first_three, COURSE_WEIGHTS)
            ))
        rows.append({
            "student": student,
            "email": _student_email(student.matricula),
            "partials": row_partials,
            "course_final": course_final,
        })

    return {
        "partial_blocks": partial_blocks,
        "matrix_rows": rows,
        "unmapped_count": sum(a.partial_id is None for a in activities),
        "course_weights": COURSE_WEIGHTS,
        "category_names": category_names,
    }
