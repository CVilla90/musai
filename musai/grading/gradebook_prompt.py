"""Read explicit professor requests for local gradebook changes."""

import re

from musai.grading.gradebook_changes import InvalidChange, named_choice, number
from musai.sega_periods import normalized


FIELDS = {
    "act": {"activity", "actividad", "outside moodle", "fuera de moodle"},
    "period": {"period", "periodo", "grading period", "periodo de evaluacion"},
    "category": {"category", "categoria"},
    "weight": {"weight", "peso", "ponderacion"},
    "bonus": {"bonus", "extra", "puntos extra"},
    "group": {"group", "grupo"},
}


def recognized(prompt):
    text = normalized(prompt).lower()
    return (bool(re.match(r"^(?:gradebook|calificador|libro de calificaciones)\b", text))
            or bool(re.match(r"^(?:add|create|record|set|update|agrega|crea|registra|asigna|actualiza)\b", text)
                    and re.search(r"\b(?:outside moodle|fuera de moodle|in the gradebook|en el calificador)\b", text)))


def parse(prompt, course, activities, roster):
    text = re.sub(r"^(?:gradebook|calificador|libro de calificaciones)\s*:\s*", "", prompt, flags=re.I)
    text = re.sub(r"^(?:add|create|agrega|crea)(?: an?| una?)? (?:activity outside moodle|actividad fuera de moodle)\s*:?\s*",
                  "activity: ", text, flags=re.I)
    fields, raw_marks = {}, []
    for line in re.split(r"[;\n]+", text):
        line = line.strip()
        if not line:
            continue
        label, sep, value = line.partition(":")
        field = next((key for key, names in FIELDS.items() if normalized(label.strip()).lower() in names), None)
        if sep and field and field not in fields:
            fields[field] = value.strip().strip('“”"')
            continue
        match = re.fullmatch(r"(?:marks?\s*:\s*|calificaciones?\s*:\s*)?(.+?)\s*=\s*(\d+(?:[.,]\d+)?%?|blank|sin nota)", line, flags=re.I)
        if not match:
            raise InvalidChange("Use an activity name and separate the Gradebook details with semicolons.")
        ident, value = match.groups()
        raw_marks.append((ident.strip(), None if normalized(value).lower() in {"blank", "sin nota"} else
                          number(value.rstrip("%").replace(",", "."))))
    if normalized(fields.get("group", course.group_code)) != normalized(course.group_code):
        raise InvalidChange("Open the Gradebook for the requested group and try again.")
    name = fields.get("act")
    if not name:
        raise InvalidChange("Include the activity name in your Gradebook request.")
    matching = [activity.id for activity in activities.values() if normalized(activity.name) == normalized(name)]
    if len(matching) > 1:
        raise InvalidChange("More than one activity uses that name.")
    ref = matching[0] if matching else "new-activity"
    configure = {key: fields[key] for key in ("period", "category", "weight", "bonus") if key in fields}
    for key in {"weight", "bonus"} & configure.keys():
        configure[key] = number(configure[key].removesuffix("%").strip().replace(",", "."), 10 if key == "bonus" else 100)
    items = []
    if configure or not matching:
        items.append({"ref": ref, "name": name, **configure})
    if not items and not raw_marks:
        raise InvalidChange("Include the marks or activity settings you want to change.")
    choices = {mat: [student.full_name] for mat, student in roster.items()}
    marks = [{"activity": ref, "matricula": named_choice(ident, choices, "Choose a student name or ID in this group."),
              "value": value} for ident, value in raw_marks]
    return {"items": items, "marks": marks, "students": []}
