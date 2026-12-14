"""Local, read-only activity evidence for the professor assistant.

Grade records are proxies for participation, not attendance or exam-attempt logs.
All queries start from an already owner-scoped course supplied by tools.py.
"""

from collections import Counter
import math

from sqlmodel import Session, select

from musai.models import Activity, Course, Enrollment, Grade, Partial, Student

PAGE_SIZE = 30
CLASSIFICATIONS = (
    "positive_to_zero", "later_unknown", "positive_both", "later_positive_only",
    "no_positive_evidence",
)
LIMITATIONS = (
    "Local recorded grades, not live Moodle, attendance or exam-attempt logs. "
    "A positive usable score is a participation proxy, not proof of an attempt. "
    "Zero does not prove absence; missing grades are unknown. "
    "positive_to_zero means at least one positive earlier score and complete usable "
    "zero scores on the selected later activities; later_unknown means the later "
    "evidence is incomplete. Neither confirms withdrawal or desertion. "
    "Unsaved manual/AI proposals and needs-review grades are not usable evidence. "
    "Imported Moodle grades may carry draft status and remain usable unless flagged. "
    "Recorded dates are local record timestamps, not submission or attendance dates. "
    "The import timestamp dates ingestion, not Moodle export generation; imports can "
    "retain older or recovery-protected grades. Roster absence means only that no "
    "current local enrollment link exists; it does not establish official withdrawal. "
    "Aggregate counts count student-course comparisons, not distinct people across groups."
)


def select_activities(s: Session, course: Course, partial_name: str,
                      category: str = "", activity_name: str = ""):
    """Resolve exact or unique partial/activity matches; never guess among duplicates."""
    partials = list(s.exec(select(Partial).where(
        Partial.course_id == course.id).order_by(Partial.id)).all())
    query = partial_name.strip().casefold()
    matches = [p for p in partials if p.name.casefold() == query]
    if not matches and query:
        matches = [p for p in partials if query in p.name.casefold()]
    if len(matches) != 1:
        return None, [], {"error": "Choose one unambiguous partial name.",
                          "available_partials": [p.name for p in partials]}
    partial = matches[0]
    activities = list(s.exec(select(Activity).where(
        Activity.course_id == course.id, Activity.partial_id == partial.id
    ).order_by(Activity.id)).all())
    category = category.strip().casefold()
    if category not in ("", "exam", "general", "special", "forum"):
        return None, [], {"error": "category must be exam, general, special, forum or empty."}
    available = [activity_info(a) for a in activities]
    if category:
        activities = [a for a in activities if a.category == category]
    query = activity_name.strip().casefold()
    if query:
        matches = [a for a in activities if str(a.id) == query]
        matches = matches or [a for a in activities if a.name.casefold() == query]
        matches = matches or [a for a in activities if query in a.name.casefold()]
        if len(matches) != 1:
            return None, [], {"error": "Choose one unambiguous activity name or id.",
                              "available_activities": available}
        activities = matches
    if not activities:
        return None, [], {"error": "No mapped activities match this partial/filter.",
                          "available_activities": available}
    return partial, activities, None


def activity_info(activity: Activity) -> dict:
    return {"id": activity.id, "name": activity.name[:200], "category": activity.category}


def snapshot(s: Session, course: Course) -> tuple:
    """Keep current members AND historical students evidenced by this course's grades.

    Enrollment is replaced on import. Joining only that table would hide precisely
    the historical students a participation comparison needs to explain.
    """
    current = set(s.exec(select(Enrollment.student_id).where(
        Enrollment.course_id == course.id)).all())
    rows = s.exec(select(Grade).join(Activity, Activity.id == Grade.activity_id).where(
        Activity.course_id == course.id).order_by(Grade.graded_at, Grade.id)).all()
    grades = {(g.student_id, g.activity_id): g for g in rows}
    ids = current | {g.student_id for g in rows}
    students = list(s.exec(select(Student).where(Student.id.in_(ids)).order_by(
        Student.full_name, Student.matricula, Student.id)).all()) if ids else []
    return students, current, grades


def grade_evidence(activity: Activity, grade: Grade | None) -> dict:
    usable = bool(grade is not None and math.isfinite(grade.value)
                  and 0 <= grade.value <= 100 and not grade.needs_review
                  and (grade.source == "moodle_csv" or grade.status == "saved"))
    return {"activity_id": activity.id, "activity": activity.name[:200],
            "category": activity.category,
            "percentage": grade.value if grade and math.isfinite(grade.value) else None,
            "status": grade.status if grade else "not_recorded",
            "source": grade.source if grade else None,
            "needs_review": grade.needs_review if grade else False,
            "recorded_at": grade.graded_at.isoformat() if grade else None,
            "usable_for_inference": usable,
            "evidence": ("positive_score" if grade.value > 0 else "zero_score") if usable
                        else ("unusable_grade" if grade else "unknown")}


def course_info(s: Session, course: Course) -> dict:
    from musai.models import Semester

    semester = s.get(Semester, course.semester_id)
    return {"group_code": course.group_code, "semester": semester.name if semester else None,
            "last_gradebook_import_at": course.gradebook_ingested_at.isoformat()
            if course.gradebook_ingested_at else None}


def activity_grades(s: Session, course: Course, partial: str, activity: str,
                    offset: int) -> dict:
    target, activities, error = select_activities(s, course, partial, activity_name=activity)
    if error:
        return {**course_info(s, course), **error}
    students, current, grades = snapshot(s, course)
    total = len(students) * len(activities)
    start = max(0, offset)
    rows = []
    # Page cells, rather than a students x activities matrix, to bound tool output.
    for index in range(start, min(start + PAGE_SIZE, total)):
        student = students[index // len(activities)]
        act = activities[index % len(activities)]
        rows.append({"name": student.full_name, "matricula": student.matricula,
                     "in_current_local_roster": student.id in current,
                     **grade_evidence(act, grades.get((student.id, act.id)))})
    return {**course_info(s, course), "partial": target.name,
            "activities": [activity_info(a) for a in activities],
            "student_count": len(students), "total_cells": total, "rows": rows,
            "next_offset": start + PAGE_SIZE if start + PAGE_SIZE < total else None,
            "limitations": LIMITATIONS}


def _stage(student_id: int, activities: list, grades: dict) -> dict:
    cells = [grade_evidence(a, grades.get((student_id, a.id))) for a in activities]
    counts = Counter(c["evidence"] for c in cells)
    positive = counts["positive_score"]
    zeros = counts["zero_score"]
    state = "positive" if positive else ("zero_only" if zeros == len(cells) else "incomplete")
    # The complete activity-level lookup is a separate, paginated tool. These examples
    # support the comparison without returning an entire gradebook to the model.
    ordered = sorted(cells, key=lambda c: c["evidence"] != "positive_score")
    dates = [c["recorded_at"] for c in cells if c["recorded_at"]]
    return {"state": state, "selected_activities": len(cells), "positive_scores": positive,
            "zero_scores": zeros, "missing_grades": counts["unknown"],
            "unusable_grades": counts["unusable_grade"],
            "latest_recorded_at": max(dates) if dates else None,
            "examples": ordered[:3], "omitted_examples": max(0, len(cells) - 3)}


def compare(s: Session, courses: list[Course], earlier_partial: str, later_partial: str,
            category: str, earlier_activity: str, later_activity: str,
            include_all_students: bool, offset: int) -> dict:
    groups, students_out = [], []
    total_counts = Counter({key: 0 for key in CLASSIFICATIONS})
    for course in sorted(courses, key=lambda c: (c.group_code, c.id)):
        info = course_info(s, course)
        first, earlier, error = select_activities(
            s, course, earlier_partial, category, earlier_activity)
        second, later, later_error = select_activities(
            s, course, later_partial, category, later_activity)
        if error or later_error:
            groups.append({**info, "comparison_available": False,
                           "earlier_error": error, "later_error": later_error})
            continue
        if {a.id for a in earlier} & {a.id for a in later}:
            groups.append({**info, "comparison_available": False,
                           "error": "Earlier and later activities must not overlap."})
            continue
        students, current, grades = snapshot(s, course)
        counts = Counter({key: 0 for key in CLASSIFICATIONS})
        historical = 0
        for student in students:
            before = _stage(student.id, earlier, grades)
            after = _stage(student.id, later, grades)
            if before["state"] == "positive":
                classification = {"positive": "positive_both", "zero_only": "positive_to_zero",
                                  "incomplete": "later_unknown"}[after["state"]]
            else:
                classification = ("later_positive_only" if after["state"] == "positive"
                                  else "no_positive_evidence")
            counts[classification] += 1
            historical += student.id not in current
            if include_all_students or classification in ("positive_to_zero", "later_unknown"):
                students_out.append({"group_code": course.group_code,
                                     "semester": info["semester"],
                                     "name": student.full_name, "matricula": student.matricula,
                                     "in_current_local_roster": student.id in current,
                                     "classification": classification,
                                     "earlier": before, "later": after})
        total_counts.update(counts)
        groups.append({**info, "comparison_available": True,
                       "earlier": {"partial": first.name,
                                   "activities": [activity_info(a) for a in earlier]},
                       "later": {"partial": second.name,
                                 "activities": [activity_info(a) for a in later]},
                       "students_compared": len(students), "current_roster_students": len(current),
                       "historical_students": historical, "counts": dict(counts)})
    start = max(0, offset)
    return {"groups": groups, "counts": dict(total_counts),
            "groups_compared": sum(g["comparison_available"] for g in groups),
            "groups_unavailable": sum(not g["comparison_available"] for g in groups),
            "students_compared": sum(total_counts.values()),
            "student_list_filter": "all" if include_all_students else "positive_to_zero and later_unknown",
            "total_matching_students": len(students_out),
            "students": students_out[start:start + PAGE_SIZE],
            "next_offset": start + PAGE_SIZE if start + PAGE_SIZE < len(students_out) else None,
            "limitations": LIMITATIONS}
