"""Build a course-scoped grading queue from saved mappings and Moodle settings."""

import re

from sqlmodel import select

from musai import activitymap
from musai.coursedates import store
from musai.grading import methods, weights
from musai.models import Activity, Partial
from musai.sega_periods import normalized

FILTERS = ("method", "period", "category", "sort")
GRADER_FILTERS = (*FILTERS, "status")
SORTS = ("name", "method", "period", "category")
UNASSIGNED_PERIOD = "unassigned"
# Forums joined on December 21, 2026 (the pilot core): a whole-forum grade in points (`forum_drafts`).
ASSISTED_MODULES = {"assign", "quiz", "forum"}
_PROMPT = re.compile(r"^¿?\s*(?:(?:please|por favor)[ ,]+|(?:go ahead and|can you|could you|puedes|podrías|podrias)\s+)?"
                     r"(?:grade|califica|calificar|calificame|califícame)\s+(.+?)\??$", re.I)
_TARGET = re.compile(r"\s+(?:only\s+for\b|just\s+for\b|for\b|solo\s+para\b|para\b)\s+", re.I)
_ALL_STUDENTS = re.compile(
    r"(?:all(?:(?: my| the)? students)?|everyone)(?: who submit(?:t)?ed(?: it)?)?"
    r"|tod[oa]s(?:(?: los| las| mis)? estudiantes)?(?: que (?:lo )?entregaron)?", re.I)
_ALL_ACTIVITIES = {"ALL ACTIVITIES", "ALL ASSIGNMENTS", "TODAS LAS ACTIVIDADES", "TODAS LAS TAREAS"}
_ACTIVITY_LIST = re.compile(r"\s*(?:,|\s+and\s+|\s+y\s+)\s*", re.I)


#: "Grade Parcial 2 when it closes", "califica el parcial 2 cuando cierre", "… on its own": grading LATER is
#: the date plan's scheduled grading (task 23 step 6), so the router decides, not this shortcut.
_LATER = re.compile(r"\b(?:when|once|cuando|al\s+(?:cerrar|cierre|terminar)|after\s+it\s+closes|on\s+its\s+own|"
                    r"by\s+itself|automatic(?:ally)?|autom[aá]tic[oa]s?|autom[aá]ticamente|por\s+s[ií]\s+sol[oa]|"
                    r"por\s+su\s+cuenta|(?:every|each)\s+(?:period|partial|parcial)|cada\s+parcial|"
                    # A day or time ahead: "on Friday at 6 pm", "el viernes a las 6", "tomorrow", "mañana".
                    r"(?:on|this|next)\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
                    r"(?:el|este|pr[oó]ximo)\s+(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)|"
                    r"at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm|h)?|a\s+las\s+\d{1,2}|tomorrow|tonight|ma[nñ]ana|"
                    r"esta\s+noche|later|m[aá]s\s+tarde|luego)\b", re.I)


def is_grading_prompt(prompt):
    return bool(_PROMPT.match(prompt.strip())) and not _LATER.search(prompt)


def rows(sess, course_id):
    partials = sess.exec(select(Partial).where(Partial.course_id == course_id))
    overrides, detected = methods.activity_settings(sess, course_id, store.snapshot(sess, course_id))
    activities = sess.exec(select(Activity).where(Activity.course_id == course_id).order_by(Activity.id))
    return activity_rows(activities, partials, overrides, detected, activitymap.unassigned_ids(sess, course_id),
                         weights.settings_for(sess, course_id).categories)


def activity_rows(activities, partials, overrides, detected, unassigned_ids, category_names=None):
    category_names = category_names or {}
    period_names = {partial.id: partial.name for partial in partials}
    result = []
    for activity in activities:
        config = methods.describe(activity, overrides, detected)
        if activity.id in unassigned_ids:
            config["period"] = ""
        method = config["method"]
        action = (
            "gradebook" if activity.moodle_modname == weights.LOCAL
            else "check" if method in {"moodle", "instructor"}
            else "draft" if method in {"assistant", "mixed", "review"} and activity.moodle_cmid
                 and activity.moodle_modname in ASSISTED_MODULES
            else "mapping"
        )
        result.append({"activity": activity, "method": method, "action": action, "settings": config,
                       "category_name": category_names.get(activity.category),
                       "category": activity.category, "period": period_names.get(activity.partial_id, config["period"])})
    return result


def has_filters(values):
    return any(values.get(field) for field in FILTERS if field != "sort")


def filtered(records, values):
    sort = values.get("sort", "name")
    key = sort if sort in SORTS else "name"
    criteria = {field: values[field] for field in GRADER_FILTERS if field != "sort" and values.get(field)}
    if criteria.get("period") == UNASSIGNED_PERIOD:
        criteria["period"] = ""
    applicable = [row for row in records if all(row.get(field) == value for field, value in criteria.items())]
    return sorted(applicable, key=lambda row: (normalized(row.get("category_name") or row[key]) if key == "category"
                                               else normalized(row[key]) if key != "name" else "",
                                               normalized(row["activity"].name), row["activity"].id))


def from_prompt(prompt, records):
    match = _PROMPT.match(" ".join(prompt.split()))
    if not match:
        return None
    def lookup(title):
        title = re.sub(r"^(?:the|el|la)\s+", "", title, flags=re.I).strip(' \"“”«»')
        exact = normalized(title)
        found = [row["activity"].id for row in records if normalized(row["activity"].name) == exact]
        # "Tarea 1" for "Tarea 1: My daily routine", when only one activity is called that.
        short = [row["activity"].id for row in records if normalized(activitymap.short_name(row["activity"].name)) == exact]
        return found or (short if len(short) == 1 else [])

    request = match.group(1).rstrip(".?!")
    direct = lookup(request)
    if len(direct) == 1:
        return {"ids": direct, "student": "", "error": ""}
    title, *target = _TARGET.split(request, maxsplit=1)
    student = ""
    if target and not _ALL_STUDENTS.fullmatch(target[0]):
        student = re.sub(r"^(?:student|estudiante|alumn[oa])\s+", "", target[0], flags=re.I).strip(' \"“”«»')
    title_key = normalized(title)
    if title_key in _ALL_ACTIVITIES:
        assignments_only = title_key in {"ALL ASSIGNMENTS", "TODAS LAS TAREAS"}
        return {"ids": [row["activity"].id for row in records if row["action"] != "mapping"
                        and (not assignments_only or row["activity"].moodle_modname == "assign")],
                "student": student, "error": ""}
    matches = [lookup(title)]
    if not matches[0]:
        matches = [lookup(part) for part in _ACTIVITY_LIST.split(title)]
    if all(len(ids) == 1 for ids in matches):
        return {"ids": list(dict.fromkeys(ids[0] for ids in matches)), "student": student, "error": ""}
    return {"ids": [], "student": student, "error": "Use the exact names of activities from this course."}
