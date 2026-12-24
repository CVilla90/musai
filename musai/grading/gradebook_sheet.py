"""Read-only Gradebook views and student filters for a single owned course."""

from collections import defaultdict
from urllib.parse import urlencode

from sqlmodel import select

from musai.grading import gradebook_changes, sega_preview, weights
from musai.grading.matrix import build_grade_matrix
from musai.models import Activity, Enrollment, Grade
from musai.sega_periods import EXTRAORDINARIO, PERIODS, SUFICIENCIA, evaluation_label, normalized


SPECIAL_KEYS = {EXTRAORDINARIO: "extraordinario", SUFICIENCIA: "suficiencia"}


def _activity_column(activity, weight, bonus=0):
    return {"key": f"activity-{activity.id}", "id": activity.id, "name": activity.name, "weight": weight,
            "activity": True, "total": False, "bonus": bonus, "category": activity.category,
            "local": activity.moodle_modname == weights.LOCAL}


def _ordinary_periods(blocks):
    periods = {}
    for index, block in enumerate(blocks):
        partial = block["partial"]
        key = f"period-{partial.id}"
        periods[key] = {
            "key": key, "partial": partial, "name": partial.name,
            "code": evaluation_label(partial.sega_evaluacion), "tone": str(index % 3 + 1), "special": False,
            "activities": [_activity_column(item["activity"], item["effective_weight_pct"], item["bonus_points"])
                           for item in block["activities"]],
            "total": {"key": key, "total": True},
        }
    return periods


def _ordinary_columns(configured):
    standard = PERIODS[:3]
    by_code = {period["code"]: period for period in configured.values()}
    if len(by_code) != len(configured) or not by_code.keys() <= set(standard):
        return configured
    periods = {}
    for index, code in enumerate(standard, 1):
        period = by_code.get(code)
        if period:
            periods[period["key"]] = {**period, "tone": str(index)}
        else:
            key = f"unconfigured-{index}"
            periods[key] = {"key": key, "partial": None, "name": code, "code": code, "tone": str(index),
                            "special": False, "activities": [], "total": {"key": key, "total": True}}
    return periods


def _special_periods(sess, course, partials, activities, view):
    mapped_periods = defaultdict(list)
    for partial in partials:
        code = evaluation_label(partial.sega_evaluacion)
        if code in SPECIAL_KEYS:
            mapped_periods[code].append(partial)
    unique = [options[0] for options in mapped_periods.values() if len(options) == 1]
    previews = {preview["period"]: preview for preview in sega_preview.periods(sess, course, unique, activities)}
    registered = {}
    periods = {}
    extra_grades = defaultdict(list)
    for index, (code, key) in enumerate(SPECIAL_KEYS.items(), 4):
        preview = previews.get(code, {})
        partial = preview.get("partial")
        registered[key] = {student["matricula"]: student["grade"] for student in preview.get("students", [])}
        columns = []
        if partial:
            mapped = [activity for activity in activities if activity.partial_id == partial.id]
            plan = weights.for_period(weights.settings_for(sess, course.id), partial, mapped, sess)
            coefficients = plan.coefficients(mapped)
            columns = [_activity_column(activity, 100 * coefficients[activity.id], plan.bonus(activity)) for activity in mapped]
            if registered[key] and mapped:
                for grade in sess.exec(select(Grade).where(
                        Grade.activity_id.in_([activity.id for activity in mapped]), Grade.source == "moodle_csv")):
                    extra_grades[grade.student_id, f"activity-{grade.activity_id}"].append(grade.value)
        periods[key] = {
            "key": key, "partial": partial, "name": code, "code": code, "tone": str(index), "special": True,
            "activities": columns, "total": {"key": key, "total": True}, "state": preview.get("state"),
        }
    special_ids = [column["id"] for period in periods.values() for column in period["activities"]]
    _, edits = gradebook_changes.grade_state(sess, special_ids)
    return periods, registered, extra_grades, edits


def _rows(matrix, ordinary, special, registered, extra_grades, edits):
    rows = []
    course_periods = tuple(ordinary)[:len(matrix["course_weights"])]
    for entry in matrix["matrix_rows"]:
        student = entry["student"]
        scores = {}
        estimates = set()
        revisions = {}
        editable = set()
        adjustments = {}
        for period, part in zip(ordinary.values(), entry["partials"]):
            for column, cell in zip(period["activities"], part["cells"]):
                scores[column["key"]] = cell["value"]
                revisions[column["key"]] = cell["revision"]
                editable.add(column["key"])
            adjustments[period["key"]] = part["adjustment"]
            if part["saved"]:
                scores[period["key"]] = part["final"]
            elif any(column["weight"] > 0 and scores[column["key"]] is not None for column in period["activities"]):
                scores[period["key"]] = part["final"]
                estimates.add(period["key"])
        if entry["course_final"] is not None and all(scores.get(key) is not None for key in course_periods):
            scores["course-final"] = entry["course_final"]
            if estimates.intersection(course_periods):
                estimates.add("course-final")
        for key, period in special.items():
            scores[key] = registered[key].get(student.matricula)
            if student.matricula in registered[key]:
                for column in period["activities"]:
                    grades = extra_grades.get((student.id, column["key"]), ())
                    edit = edits.get((student.id, column["id"]))
                    editable.add(column["key"])
                    if edit:
                        scores[column["key"]] = edit.value
                        revisions[column["key"]] = edit.id
                    elif len(grades) == 1 and 0 <= grades[0] <= 100:
                        scores[column["key"]] = grades[0]
        rows.append({"student": student, "scores": scores, "estimates": estimates, "revisions": revisions,
                     "editable": editable, "adjustments": adjustments})
    return rows


def finals(sess, course) -> dict[int, dict[int, tuple[float, bool]]]:
    """`{period id: {student id: (grade from 0 to 10, still an estimate)}}`, as the Gradebook page shows them."""
    matrix = build_grade_matrix(sess, course)
    ordinary = _ordinary_periods(matrix["partial_blocks"])
    rows = _rows(matrix, ordinary, {}, {}, {}, {})
    return {period["partial"].id: {row["student"].id: (row["scores"][key], key in row["estimates"]) for row in rows
                                   if row["scores"].get(key) is not None} for key, period in ordinary.items()}


def build_sheet(sess, course, *, partials, activities, view):
    matrix = build_grade_matrix(sess, course, partials=partials, activities=activities)
    ordinary = _ordinary_periods(matrix["partial_blocks"])
    ordinary_columns = _ordinary_columns(ordinary)
    special, registered, extra_grades, edits = _special_periods(sess, course, partials, activities, view)
    periods = ordinary_columns | special
    if view not in {"summary", "detailed", "notes"} and view not in periods:
        view = "summary"
    if view in periods:
        period = periods[view]
        groups = [{**period, "columns": [*[column for column in period["activities"] if column["weight"] > 0 or column["bonus"] > 0],
                                        period["total"]]}]
    elif view == "detailed":
        groups = [{**period, "columns": [*period["activities"], period["total"]]} for period in ordinary_columns.values()]
        groups.append({"key": "course-final", "tone": "final", "columns": [{"key": "course-final", "total": True}]})
        groups.extend({**period, "columns": [period["total"]]} for period in special.values())
    elif view == "summary":
        groups = [{**period, "columns": [period["total"]]} for period in periods.values()]
    else:
        groups = []
    rows = _rows(matrix, ordinary, special, registered, extra_grades, edits)
    if view == "notes":
        notes = defaultdict(list)
        source = select(Grade, Activity.name).join(Activity, Activity.id == Grade.activity_id).join(
            Enrollment, Enrollment.student_id == Grade.student_id
        ).where(Activity.course_id == course.id, Enrollment.course_id == course.id,
                Grade.note.is_not(None)).order_by(Grade.graded_at.desc(), Grade.id.desc())
        for grade, name in sess.exec(source).unique():
            if grade.note.strip():
                notes[grade.student_id].append({"activity": name, "note": grade.note, "date": grade.graded_at})
        rows = [{**row, "notes": notes[row["student"].id]} for row in rows if notes[row["student"].id]]
    return {"view": view, "periods": periods, "groups": groups, "rows": rows}


def filter_sheet(sheet, course_id, params, pass_mark):
    columns = [column for group in sheet["groups"] for column in group["columns"]]
    keys = {column["key"] for column in columns}
    totals = [column["key"] for column in columns if column["total"]]
    requested_column = params.get("grade", "")
    grade_column = requested_column if requested_column in totals else next(iter(totals), "")
    grade_state = params.get("status", "")
    if grade_state not in {"missing", "passing", "below"} or not grade_column:
        grade_state = ""
    query = params.get("q", "").strip()[:120]
    requested_sort = params.get("sort", "")
    sort = requested_sort if requested_sort in keys | {"student", "id"} else "student"
    descending = params.get("direction") == "desc"

    rows = [row for row in sheet["rows"]
            if normalized(query) in normalized(row["student"].full_name + " " + row["student"].matricula)]
    if grade_state:
        def matches(row):
            value = row["scores"].get(grade_column)
            if grade_state == "missing":
                return value is None
            return value is not None and (value >= pass_mark if grade_state == "passing" else value < pass_mark)
        rows = [row for row in rows if matches(row)]

    if sort in {"student", "id"}:
        field = "full_name" if sort == "student" else "matricula"
        rows.sort(key=lambda row: normalized(getattr(row["student"], field)), reverse=descending)
    else:
        present = [row for row in rows if row["scores"].get(sort) is not None]
        present.sort(key=lambda row: row["scores"][sort], reverse=descending)
        rows = present + [row for row in rows if row["scores"].get(sort) is None]

    query_args = {"view": sheet["view"], "q": query, "grade": grade_column if grade_state else "",
                  "status": grade_state, "sort": sort, "direction": "desc" if descending else ""}

    def href(endpoint="/grades", **changes):
        querystring = urlencode({key: value for key, value in (query_args | changes).items() if value})
        return f"/courses/{course_id}{endpoint}" + (f"?{querystring}" if querystring else "")

    return {"filtered_rows": rows, "filter_query": query, "filter_status": grade_state,
            "filter_grade": grade_column, "filter_totals": totals, "sort_key": sort,
            "sort_direction": "descending" if descending else "ascending", "sheet_url": href,
            "has_estimates": any(row["estimates"].intersection(keys) for row in rows)}
