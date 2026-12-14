"""Local gradebook marks and the shared change plan for the UI, Excel and assistant."""

from collections import defaultdict
from math import isfinite

from sqlalchemy import update
from sqlmodel import select

from musai.grading import weights
from musai.models import (Activity, Course, Enrollment, Grade, GradebookEnrollment,
                          GradebookItem, GradebookMark, Partial, Student)
from musai.sega_periods import evaluation_label, is_special_period, normalized


class InvalidChange(ValueError):
    pass


def number(value, upper=100):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise InvalidChange("Enter a number between 0 and {limit}.", upper)
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise InvalidChange("Enter a number between 0 and {limit}.", upper) from None
    if not isfinite(result) or not 0 <= result <= upper:
        raise InvalidChange("Enter a number between 0 and {limit}.", upper)
    return round(result, 8)


def lock_course(sess, course):
    sess.execute(update(Course).where(Course.id == course.id).values(id=Course.id))


def grade_state(sess, activity_ids):
    if not activity_ids:
        return {}, {}
    imported = {}
    for grade in sess.exec(select(Grade).where(Grade.activity_id.in_(activity_ids))
                           .order_by(Grade.graded_at, Grade.id)):
        imported[grade.student_id, grade.activity_id] = grade
    edits = {}
    for edit in sess.exec(select(GradebookMark).where(GradebookMark.activity_id.in_(activity_ids))
                          .order_by(GradebookMark.id)):
        edits[edit.student_id, edit.activity_id] = edit
    return imported, edits


def current(imported, edits, student_id, activity_id):
    key = (student_id, activity_id)
    edit = edits.get(key)
    grade = edit or imported.get(key)
    return (grade.value if grade else None, edit.id if edit else None)


def course_data(sess, course):
    activities = {activity.id: activity for activity in sess.exec(select(Activity).where(
        Activity.course_id == course.id))}
    periods = {partial.id: partial for partial in sess.exec(select(Partial).where(
        Partial.course_id == course.id).order_by(Partial.id))}
    students = {student.matricula: student for student in sess.exec(select(Student).join(Enrollment).where(
        Enrollment.course_id == course.id))}
    return activities, periods, students


def eligible_special(sess, course, periods):
    from musai.grading.sega_preview import _special_rosters

    if not any(is_special_period(period.sega_evaluacion) for period in periods.values()):
        return {}
    rosters = _special_rosters(sess, course)
    return {period.id: {student["matricula"] for student in candidates[0]["students"]}
            for period in periods.values()
            if len(candidates := rosters.get(evaluation_label(period.sega_evaluacion), [])) == 1
            and candidates[0]["current"]}


def named_choice(value, choices, error):
    matches = [key for key, labels in choices.items()
               if any(normalized(str(value)) == normalized(str(label)) for label in (key, *labels))]
    if len(matches) != 1:
        raise InvalidChange(error)
    return matches[0]


def prepare(sess, course, *, items=(), marks=(), students=()):
    activities, periods, roster = course_data(sess, course)
    setup = weights.settings_for(sess, course.id)
    labels = weights.labels_for(setup)
    categories = {key: [label] for key, label in labels.items()}
    categories[weights.DEFAULT] += ["Predeterminada"]
    categories[weights.UNASSIGNED] += ["Sin asignar"]
    for key, label in {"general": "General", "special": "Especial", "exam": "Examen", "forum": "Foro"}.items():
        categories[key].append(label)
    period_names = {"PARCIAL 1": "Partial 1", "PARCIAL 2": "Partial 2",
                    "EXAMEN FINAL ORDINARIO": "Final Ordinary Exam", "EXTRAORDINARIO": "Make-up Exam",
                    "TITULO SUFICIENCIA": "Título de suficiencia"}
    period_choices = {key: [obj.name, code, period_names.get(code, code)]
                      for key, obj in periods.items() if (code := evaluation_label(obj.sega_evaluacion))}
    local = {item.activity_id: item for item in sess.exec(select(GradebookItem).where(
        GradebookItem.activity_id.in_(activities)))}
    new_items = {}
    for spec in items:
        ref = spec["ref"]
        existing = activities.get(ref)
        if type(ref) is int and existing is None:
            raise InvalidChange("Choose an activity and student in this course.")
        if existing and ref not in local:
            raise InvalidChange("Only activities outside Moodle can be reconfigured here.")
        name = " ".join(str(spec.get("name", existing.name if existing else "") or "").split())
        if not name or len(name) > 180 or ref in new_items:
            raise InvalidChange("Enter a unique activity with a name of up to 180 characters.")
        period_id = named_choice(spec.get("period", existing.partial_id if existing else ""), period_choices,
                                 "Choose a grading period in this course.")
        category = named_choice(spec.get("category", existing.category if existing else weights.DEFAULT),
                                categories, "Choose a category in this course.")
        config = local.get(ref)
        initial = ([existing.name, existing.partial_id, existing.category, config.weight_pct, config.bonus_points]
                   if existing and config else None)
        if "expected_item" in spec and spec["expected_item"] != initial:
            raise InvalidChange("An activity changed since you opened the Gradebook. Reload it and try again.")
        weight = number(spec.get("weight", config.weight_pct if config else None))
        bonus = number(spec.get("bonus", config.bonus_points if config else None), 10) or None
        if category == weights.UNASSIGNED:
            weight = bonus = None
        if bonus and weight is not None:
            raise InvalidChange("Choose a weight or bonus for a graded category.")
        if existing and is_special_period(periods[period_id].sega_evaluacion) and existing.partial_id != period_id:
            if sess.exec(select(GradebookMark.id).where(GradebookMark.activity_id == ref).limit(1)).first() is not None:
                raise InvalidChange("An activity with marks cannot be moved into a special exam.")
        new_items[ref] = {"ref": ref, "name": name, "period": period_id, "category": category,
                          "weight": weight, "bonus": bonus, "expected_item": initial}

    projected = defaultdict(list)
    for activity in activities.values():
        if activity.id not in new_items:
            config = local.get(activity.id)
            projected[activity.partial_id].append((activity.category, config.weight_pct if config else None,
                                                   activity.moodle_modname))
    for item in new_items.values():
        projected[item["period"]].append((item["category"], item["weight"], weights.LOCAL))
    for item in new_items.values():
        matches = sum(normalized(row.name) == normalized(item["name"]) for row in activities.values()
                      if row.id not in new_items and row.id in local)
        matches += sum(normalized(row["name"]) == normalized(item["name"]) for row in new_items.values())
        if matches != 1:
            raise InvalidChange("An activity outside Moodle already uses that name.")
    for period_id in {item["period"] for item in new_items.values()}:
        plan = weights.for_period(setup, periods[period_id], [
            Activity(course_id=course.id, name="", category=category, moodle_modname=source)
            for category, _, source in projected[period_id]])
        totals = defaultdict(float)
        for category, weight, _ in projected[period_id]:
            if weight is not None:
                totals[plan.bucket(category)] += weight
        if any(weight > plan.shares.get(bucket, 0) * 100 + 1e-7 for bucket, weight in totals.items()):
            raise InvalidChange("Activity weights exceed the available percentage in a category.")

    new_students = {}
    for entry in students:
        mat = str(entry["matricula"]).strip()
        name = " ".join(str(entry.get("name") or "").split())
        if not mat.isascii() or not mat.isdigit() or len(mat) > 32 or not name or len(name) > 180:
            raise InvalidChange("Enter a student name and a numeric student ID.")
        if mat in new_students:
            raise InvalidChange("A student ID appears more than once.")
        known = sess.exec(select(Student).where(Student.matricula == mat)).first()
        if mat not in roster:
            new_students[mat] = known.full_name if known else name

    imported, edits = grade_state(sess, {mark["activity"] for mark in marks if mark["activity"] in activities})
    special_ids = {period.id for period in periods.values() if is_special_period(period.sega_evaluacion)}
    eligibility = eligible_special(sess, course, periods) if special_ids else {}
    proposed = []
    seen = set()
    for mark in marks:
        mat, ref = str(mark["matricula"]), mark["activity"]
        info = new_items.get(ref)
        activity = activities.get(ref)
        period_id = info["period"] if info else activity.partial_id if activity else None
        if (not info and not activity) or (mat not in roster and mat not in new_students):
            raise InvalidChange("Choose an activity and student in this course.")
        if period_id in special_ids and mat not in eligibility.get(period_id, ()):
            raise InvalidChange("Refresh the special exam roster and use a registered student.")
        if (mat, ref) in seen:
            raise InvalidChange("A mark appears more than once.")
        seen.add((mat, ref))
        actual, revision = current(imported, edits, roster[mat].id, ref) if mat in roster else (None, None)
        value = number(mark.get("value"))
        if "expected" in mark and mark["expected"] != [actual, revision] and value != actual:
            raise InvalidChange("A mark changed since you opened the Gradebook. Reload it and try again.")
        if value != actual:
            proposed.append({"matricula": mat, "activity": ref, "value": value, "expected": [actual, revision],
                             "student_name": roster[mat].full_name if mat in roster else new_students[mat],
                             "activity_name": info["name"] if info else activity.name})
    return {"items": list(new_items.values()), "marks": proposed,
            "students": [{"matricula": mat, "name": name} for mat, name in new_students.items()]}


def apply(sess, professor, course, plan, origin):
    activities, periods, roster = course_data(sess, course)
    recalculate = defaultdict(set)
    for student in plan["students"]:
        mat = student["matricula"]
        row = sess.exec(select(Student).where(Student.matricula == mat)).first()
        if row is None:
            row = Student(matricula=mat, full_name=student["name"])
            sess.add(row)
            sess.flush()
        sess.add(Enrollment(course_id=course.id, student_id=row.id))
        sess.add(GradebookEnrollment(course_id=course.id, student_id=row.id))
        roster[mat] = row
    for item in plan["items"]:
        row = activities.get(item["ref"])
        if row is None:
            row = Activity(course_id=course.id, moodle_modname=weights.LOCAL,
                           name=item["name"], category=item["category"])
        elif row.partial_id:
            recalculate[row.partial_id].update(student.id for student in roster.values())
        row.name, row.category, row.partial_id = item["name"], item["category"], item["period"]
        sess.add(row)
        sess.flush()
        config = sess.get(GradebookItem, row.id) or GradebookItem(activity_id=row.id)
        config.weight_pct, config.bonus_points = item["weight"], item["bonus"]
        sess.add(config)
        activities[item["ref"]] = row
        recalculate[row.partial_id].update(student.id for student in roster.values())
    for mark in plan["marks"]:
        activity, student = activities[mark["activity"]], roster[mark["matricula"]]
        sess.add(GradebookMark(activity_id=activity.id, student_id=student.id, professor_id=professor.id,
                              previous=mark["expected"][0], value=mark["value"], origin=origin))
        if activity.partial_id:
            recalculate[activity.partial_id].add(student.id)
    sess.flush()
    from musai.web.routes_partial import _persist, _preserve_curve

    for period_id, student_ids in recalculate.items():
        period = periods[period_id]
        if not is_special_period(period.sega_evaluacion):
            _persist(sess, course, period, mode_setter=_preserve_curve, student_ids=student_ids, skip_unmarked=True)
