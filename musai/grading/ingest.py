"""Ingest a Moodle gradebook export into the DB under one Course.

Idempotent upsert: re-running with a fresh export updates student names and grade
values in place (so a re-fetch each week stays the source of truth) without
disturbing the activity→partial mapping a professor has already made.

Used by both ``musai.seed`` (loads the bundled sample) and the Moodle export
adapter (``musai.automation.moodle_export``) after a live download.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, select

from musai.models import Course, Student, Enrollment, Activity, Grade, GradebookEnrollment, RecoveryWindow
from musai.grading.importer import load_gradebook, load_roster


def _is_blank_name(name: str | None, matricula: str) -> bool:
    """True if a stored name is just a placeholder we should overwrite with the real one."""
    if not name:
        return True
    n = name.strip()
    return n == "" or n == matricula or n.lower().startswith("student ")


def protected_activity_ids(sess: Session, course_id: int) -> set[int]:
    return {activity["id"] for window in sess.exec(select(RecoveryWindow).where(RecoveryWindow.course_id == course_id))
            for activity in json.loads(window.baseline_json)["activities"]}


def ingest_gradebook(sess: Session, course: Course, ods_path: str | Path, *,
                     activity_ids: set[int] | None = None, student_targets: dict[int, set[str]] | None = None,
                     instructor_notes: dict[tuple[int, str], str] | None = None) -> dict:
    """Upsert students, activities and grades from one export into ``course``.

    Returns a counts dict for logging/auditing. Commits nothing — the caller owns
    the transaction.
    """
    activity_map: dict[str, Activity] = {}
    if activity_ids is None:
        grades_df = load_gradebook(ods_path)
    else:
        by_name = defaultdict(list)
        for activity in sess.exec(select(Activity).where(Activity.course_id == course.id)):
            if activity.moodle_modname == "gradebook":
                continue
            by_name[activity.moodle_item_name or activity.name].append(activity)
        activity_map = {name: rows[0] for name, rows in by_name.items()
                        if len(rows) == 1 and rows[0].id in activity_ids}
        grades_df = load_gradebook(ods_path, activity_names=set(activity_map))
    roster_df = load_roster(ods_path)
    name_by_mat = dict(zip(roster_df["matricula"], roster_df["full_name"]))

    counts = {
        "students_new": 0, "students_renamed": 0, "enrollments_new": 0,
        "enrollments_removed": 0,
        "activities_new": 0,
        "grades_new": 0, "grades_updated": 0, "grades_removed": 0,
        "ambiguous": list(grades_df.attrs.get("ambiguous") or []),
    }
    grade_names = grades_df["activity"].unique().tolist()
    if activity_ids is not None:
        counts["matched_activity_ids"] = [activity_map[name].id for name in grade_names]
    if student_targets:
        allowed_by_name = {
            name: student_targets[activity.id] for name, activity in activity_map.items()
            if activity.id in student_targets
        }
        if allowed_by_name:
            keep = [name not in allowed_by_name or mat in allowed_by_name[name]
                    for name, mat in zip(grades_df["activity"], grades_df["matricula"])]
            grades_df = grades_df.loc[keep]

    # ── Students + enrollments ────────────────────────────────────────────────
    # The ROSTER is the authoritative enrollment list, not the grade rows. At the start of
    # a semester the course has students but no activities at all, so a gradebook-driven
    # loop would ingest zero students. Union of both, roster first, so ordering is stable.
    matriculas = list(roster_df["matricula"]) if activity_ids is None else []
    seen = set(matriculas)
    for mat in grades_df["matricula"].unique().tolist():
        if mat not in seen:
            matriculas.append(mat)
            seen.add(mat)

    student_map: dict[str, Student] = {}
    for mat in matriculas:
        real_name = name_by_mat.get(mat, mat)
        student = sess.exec(select(Student).where(Student.matricula == mat)).first()
        if student is None:
            student = Student(matricula=mat, full_name=real_name)
            sess.add(student)
            sess.flush()
            counts["students_new"] += 1
        elif _is_blank_name(student.full_name, mat) and real_name != mat:
            student.full_name = real_name
            sess.add(student)
            counts["students_renamed"] += 1
        student_map[mat] = student

        if activity_ids is not None:
            continue
        enr = sess.exec(
            select(Enrollment).where(
                Enrollment.student_id == student.id,
                Enrollment.course_id == course.id,
            )
        ).first()
        if enr is None:
            sess.add(Enrollment(student_id=student.id, course_id=course.id))
            counts["enrollments_new"] += 1
    sess.flush()

    # The export roster is the current course membership.  Upsert-only ingestion made
    # withdrawals permanent: 1-LED-A's fresh 30-person export still rendered 33 students,
    # and those three stale rows would have received computed grades and appeared in SEGA
    # preparation.  Remove only this course's absent Enrollment links.  Student and Grade
    # history remain intact, and another course's membership is outside this query.
    if activity_ids is None:
        current_ids = {student.id for student in student_map.values() if student.id is not None}
        current_ids.update(sess.exec(select(GradebookEnrollment.student_id).where(
            GradebookEnrollment.course_id == course.id)))
        for enrollment in sess.exec(select(Enrollment).where(Enrollment.course_id == course.id)):
            if enrollment.student_id not in current_ids:
                sess.delete(enrollment)
                counts["enrollments_removed"] += 1
        sess.flush()

    # ── Activities (preserve any existing partial/category mapping) ───────────
    for act_name in grade_names if activity_ids is None else ():
        act = sess.exec(
            select(Activity).where(
                Activity.course_id == course.id,
                Activity.moodle_item_name == act_name,
            )
        ).first()
        if act is None:
            act = Activity(
                course_id=course.id,
                name=act_name,
                moodle_item_name=act_name,
                category="general",   # default; remapped via the cockpit
            )
            sess.add(act)
            sess.flush()
            counts["activities_new"] += 1
        activity_map[act_name] = act

    # A recovery export contains raw Moodle scores, not timestamp-qualified recovery
    # scores. Keep the recorded activity grades until the separate proposal is reviewed.
    protected_ids = protected_activity_ids(sess, course.id)
    captured = defaultdict(set)
    removed: list[tuple[str, str]] = []  # cells Moodle shows empty, in a full import

    # ── Grades (upsert value in place) ────────────────────────────────────────
    for _, row in grades_df.iterrows():
        pct = row["pct"]
        if pct is None or not math.isfinite(pct):
            if activity_ids is None and bool(row.get("blank", False)):
                removed.append((row["matricula"], row["activity"]))
            continue
        student = student_map.get(row["matricula"])
        activity = activity_map.get(row["activity"])
        if not student or not activity:
            continue
        target = student_targets.get(activity.id) if student_targets is not None else None
        if target is not None and row["matricula"] not in target:
            continue
        if activity.id in protected_ids:
            counts["recovery_grades_preserved"] = counts.get("recovery_grades_preserved", 0) + 1
            continue

        grade = sess.exec(
            select(Grade).where(
                Grade.student_id == student.id,
                Grade.activity_id == activity.id,
            )
        ).first()
        if grade is None:
            grade = Grade(
                student_id=student.id,
                activity_id=activity.id,
                value=float(pct),
                source="moodle_csv",
            )
            sess.add(grade)
            counts["grades_new"] += 1
        elif abs(grade.value - float(pct)) > 1e-9:
            grade.value = float(pct)
            grade.graded_at = datetime.utcnow()
            sess.add(grade)
            counts["grades_updated"] += 1
        if student_targets is not None:
            if grade.source != "moodle_csv":
                grade.source = "moodle_csv"
                sess.add(grade)
            captured[activity.id].add(row["matricula"])
            note = (instructor_notes or {}).get((activity.id, row["matricula"]))
            if note and note not in (grade.note or ""):
                grade.note = "\n".join(part for part in (grade.note, note) if part)
                sess.add(grade)

    # A mark deleted in Moodle goes here too: MUS+AI only copied it. A mark graded in MUS+AI (another `source`)
    # stays: Moodle may not have it yet.
    for matricula, name in removed:
        student, activity = student_map.get(matricula), activity_map.get(name)
        if student is None or activity is None or activity.id in protected_ids:
            continue
        for grade in sess.exec(select(Grade).where(Grade.student_id == student.id, Grade.activity_id == activity.id,
                                                   Grade.source == "moodle_csv")):
            sess.delete(grade)
            counts["grades_removed"] += 1

    # Stamped here rather than in either caller, because there are two roads in (the CLI's
    # `moodle_export._ingest` and the cockpit's job) and a timestamp set in one of them is a
    # timestamp that silently stops being written the day somebody adds a third.
    # ⚠️ It records when the file was INGESTED, not when Moodle produced it — close enough for
    # "how old is this number", and honest about which event it names.
    if activity_ids is None:
        course.gradebook_ingested_at = datetime.utcnow()
        sess.add(course)
    if student_targets is not None:
        counts["captured_students"] = {activity_id: sorted(matriculas) for activity_id, matriculas in captured.items()}

    return counts
