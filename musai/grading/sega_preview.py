"""Project the grades MUSAI has captured into course-specific SEGA review lists."""

from collections import defaultdict

from sqlmodel import select

from musai import special_exams
from musai.grading import weights
from musai.grading.engine import ActivityResult
from musai.models import Enrollment, Grade, GradebookMark, PartialGrade, SegaExamSnapshot, Student
from musai.sega_periods import evaluation_label, is_special_period


def _special_rosters(sess, course):
    snapshot = sess.get(SegaExamSnapshot, (course.professor_id, course.semester_id))
    exams = special_exams.records(snapshot)
    matches = special_exams.match_courses(sess, course.professor_id, course.semester_id, exams)
    rosters = defaultdict(list)
    for exam in exams:
        matched = matches.get(exam["key"])
        if matched and matched.id == course.id:
            rosters[exam["period"]].append(exam)
    return rosters


def _special_preview(sess, partial, mapped, rosters):
    if (len(mapped) != 1 or mapped[0].moodle_modname != "quiz" or not mapped[0].moodle_cmid
            or mapped[0].category != "exam"
            or (partial.weight_general, partial.weight_special, partial.weight_exam) != (0, 0, 1)):
        return {"state": "mapping", "students": []}
    activity = mapped[0]
    grades = defaultdict(list)
    for matricula, value in sess.exec(select(Student.matricula, Grade.value)
                                     .join(Grade, Grade.student_id == Student.id)
                                     .where(Grade.activity_id == activity.id, Grade.source == "moodle_csv")):
        grades[matricula].append(value)
    captured = {matricula: values[0] for matricula, values in grades.items()
                if len(values) == 1 and 0 <= values[0] <= 100}
    basis = {"activity": activity, "captured": len(captured), "students": []}
    candidates = rosters[evaluation_label(partial.sega_evaluacion)]
    if len(candidates) != 1 or not candidates[0]["current"]:
        return {**basis, "state": "registrations"}
    exam = candidates[0]
    students = [{**student, "moodle_grade": captured.get(student["matricula"]),
                 "grade": round(captured[student["matricula"]] / 10, 1) if student["matricula"] in captured else None}
                for student in exam["students"]]
    students.sort(key=lambda student: (student["name"].casefold(), student["matricula"]))
    return {**basis, "state": "captured", "students": students, "date": exam["date"],
            "roster_checked_at": special_exams.display_checked_at(exam["roster_checked_at"])
            if exam.get("roster_checked_at") else None}


def _weighted_special_preview(sess, partial, mapped, rosters, plan):
    counts = plan.counts(mapped)
    coefficients = plan.coefficients(mapped)
    required = [activity for activity in mapped if coefficients[activity.id] > 0]
    bonuses = [activity for activity in mapped if plan.bonus(activity)]
    if (not required or any(not activity.moodle_cmid and activity.moodle_modname != weights.LOCAL for activity in required)
            or any(share > 0 and not counts[key] for key, share in plan.shares.items())):
        return {"state": "weighted_mapping", "students": []}
    candidates = rosters[evaluation_label(partial.sega_evaluacion)]
    if len(candidates) != 1 or not candidates[0]["current"]:
        return {"state": "registrations", "students": []}
    exam = candidates[0]
    roster = {student["matricula"] for student in exam["students"]}
    grades = defaultdict(list)
    for matricula, activity_id, value in sess.exec(
        select(Student.matricula, Grade.activity_id, Grade.value)
        .join(Student, Grade.student_id == Student.id)
        .where(Grade.activity_id.in_([activity.id for activity in required]),
               Grade.source == "moodle_csv", Student.matricula.in_(roster))
    ):
        grades[matricula, activity_id].append(value)
    overrides = {}
    for matricula, edit in sess.exec(select(Student.matricula, GradebookMark)
                                    .join(Student, Student.id == GradebookMark.student_id)
                                    .where(GradebookMark.activity_id.in_([activity.id for activity in required + bonuses]),
                                           Student.matricula.in_(roster)).order_by(GradebookMark.id)):
        overrides[matricula, edit.activity_id] = edit.value

    students = []
    for student in exam["students"]:
        results = []
        for activity in required:
            key = student["matricula"], activity.id
            values = grades[key]
            value = overrides[key] if key in overrides else values[0] if len(values) == 1 else None
            if value is None or not 0 <= value <= 100:
                break
            results.append(ActivityResult(activity.id, activity.category, activity.name, value))
        if len(results) == len(required):
            results.extend(ActivityResult(activity.id, activity.category, activity.name,
                                          overrides.get((student["matricula"], activity.id))) for activity in bonuses)
            grade, _, _ = plan.breakdown(results)
            if grade is not None:
                grade = min(100, grade + 10 * plan.earned_bonus(results))
        else:
            grade = None
        students.append({**student, "moodle_grade": grade, "grade": round(grade / 10, 1) if grade is not None else None})
    students.sort(key=lambda student: (student["name"].casefold(), student["matricula"]))
    return {"state": "captured", "students": students, "date": exam["date"],
            "weighted": True, "captured": sum(student["grade"] is not None for student in students),
            "roster_checked_at": special_exams.display_checked_at(exam["roster_checked_at"])
            if exam.get("roster_checked_at") else None}


def periods(sess, course, partials, activities):
    setup = weights.settings_for(sess, course.id)
    rosters = _special_rosters(sess, course) if any(is_special_period(p.sega_evaluacion) for p in partials) else {}
    result = []
    for partial in partials:
        mapped = [activity for activity in activities if activity.partial_id == partial.id]
        special = is_special_period(partial.sega_evaluacion)
        plan = weights.for_period(setup, partial, mapped, sess)
        if special:
            mapped = [activity for activity in mapped if activity.category != weights.UNASSIGNED]
            overrides = sess.exec(select(GradebookMark.id).where(
                GradebookMark.activity_id.in_([activity.id for activity in mapped])).limit(1)).first() if mapped else None
            if str(partial.id) in setup.periods or plan.items or overrides or (mapped and not plan.legacy):
                preview = _weighted_special_preview(sess, partial, mapped, rosters, plan)
            else:
                preview = _special_preview(sess, partial, mapped, rosters)
        else:
            grades = sess.exec(select(PartialGrade, Student).join(Student, Student.id == PartialGrade.student_id)
                               .join(Enrollment, Enrollment.student_id == Student.id)
                               .where(PartialGrade.partial_id == partial.id, Enrollment.course_id == course.id)
                               .distinct().order_by(Student.full_name, Student.matricula)).all()
            binding = plan.binding(mapped) if mapped or str(partial.id) in setup.periods else None
            current = [(grade, student) for grade, student in grades if weights.matches_computation(grade, binding)]
            students = [{"matricula": student.matricula, "name": student.full_name, "grade": grade.sega_value,
                         "saved": grade.sega_status == "saved"} for grade, student in current]
            preview = {"state": "computed", "students": students, "date": partial.sega_date,
                       "needs_recompute": len(current) != len(grades)}
        result.append({**preview, "partial": partial, "special": special,
                       "period": evaluation_label(partial.sega_evaluacion), "n_activities": len(mapped)})
    return result
