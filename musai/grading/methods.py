"""Grading settings shared by activity mapping and the course grading queue."""

from sqlmodel import select

from musai.models import Activity, ActivityGradingOverride
from musai.sega_periods import EXTRAORDINARIO, normalized

LABELS = {
    "review": "Needs review", "moodle": "Moodle", "assistant": "Course Assistant",
    "mixed": "Mixed", "instructor": "Instructor", "ungraded": "Ungraded",
}
AUTOMATIC_QUIZ_TYPES = frozenset({
    "calculated", "calculatedmulti", "calculatedsimple", "ddimageortext", "ddmarker",
    "ddwtos", "gapselect", "match", "multianswer", "multichoice", "numerical", "ordering",
    "randomsamatch", "shortanswer", "truefalse",
})
_QUIZ_SLOTS = """html => {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  const slots = [...doc.querySelectorAll('li.slot[id^="slot-"]')];
  return {classes: [...doc.body.classList], types: slots.map(slot =>
    [...slot.classList].find(value => value.startsWith('qtype_'))?.slice(6) || '')};
}"""


def quiz_method(types, behaviour):
    assessed = set(types) - {"description"}
    if not assessed or not assessed <= AUTOMATIC_QUIZ_TYPES | {"essay"}:
        return "review"
    if behaviour == "manualgraded" or assessed == {"essay"}:
        return "assistant"
    return "mixed" if "essay" in assessed else "moodle"


def inspect_settings(site, snapshot, module_ids=None):
    """Read the activity settings with the professor's existing Moodle session."""
    from playwright.sync_api import Error as BrowserError

    from musai.coursebuild.content_moodle import MODULE_FORM, QUIZ_EDITOR, MoodleSourceError, all_values

    for section in snapshot["sections"]:
        for item in section["activities"]:
            kind, cmid = item["modname"], str(item["cmid"])
            if kind not in {"assign", "forum", "quiz"} or not cmid.isdigit():
                continue
            if module_ids is not None and cmid not in module_ids:
                continue
            item["grading_method"] = "review"
            try:
                form = site.form(f"{MODULE_FORM}?update={cmid}",
                                 {"course": str(site.course_id), "update": cmid})
                data = all_values(form)
                if kind == "quiz" and data.get("preferredbehaviour"):
                    response = site.request(f"{QUIZ_EDITOR}?cmid={cmid}")
                    quiz = site.page.evaluate(_QUIZ_SLOTS, response.text()) if response.ok else None
                    if quiz and {f"cmid-{cmid}", f"course-{site.course_id}"} <= set(quiz["classes"]):
                        item["grading_method"] = quiz_method(quiz["types"], data["preferredbehaviour"])
                elif kind == "assign":
                    grade = data.get("grade[modgrade_type]")
                    if grade == "none":
                        item["grading_method"] = "ungraded"
                    elif grade in {"point", "scale"}:
                        item["grading_method"] = "assistant"
                elif kind == "forum":
                    grade = data.get("grade_forum[modgrade_type]")
                    ratings = data.get("assessed")
                    if grade == "point":
                        item["grading_method"] = "assistant"
                    elif grade == "scale" or ratings and ratings != "0":
                        item["grading_method"] = "instructor"
                    elif ratings == "0" and grade in {"none", ""}:
                        item["grading_method"] = "ungraded"
            except (BrowserError, MoodleSourceError):
                continue


def activity_settings(sess, course_id, snapshot):
    overrides = dict(sess.exec(select(ActivityGradingOverride.activity_id, ActivityGradingOverride.method)
                     .join(Activity, Activity.id == ActivityGradingOverride.activity_id)
                     .where(Activity.course_id == course_id)).all())
    detected = {}
    for section in (snapshot or {}).get("sections", []):
        title = normalized(section.get("name") or "").replace("-", " ")
        special = title in {"MAKE UP EXAM", "MAKEUP EXAM", EXTRAORDINARIO, "EXAMEN EXTRAORDINARIO"}
        for item in section.get("activities", []):
            if item.get("cmid"):
                detected[str(item["cmid"])] = (item.get("grading_method"), EXTRAORDINARIO if special else "")
    return overrides, detected


def describe(activity, overrides, detected):
    if activity.moodle_modname == "gradebook":
        return {"method": "instructor", "detected": "instructor", "override": "", "period": ""}
    method, period = detected.get(str(activity.moodle_cmid), (None, ""))
    if method not in LABELS:
        method = "assistant" if activity.ai_gradable else "review"
    saved = overrides.get(activity.id, "")
    return {"method": saved or method, "detected": method, "override": saved, "period": period}


def set_override(sess, activity_id, method):
    if method and method not in LABELS:
        raise ValueError("Choose a listed grading method.")
    override = sess.get(ActivityGradingOverride, activity_id)
    if method:
        override = override or ActivityGradingOverride(activity_id=activity_id, method=method)
        override.method = method
        sess.add(override)
    elif override is not None:
        sess.delete(override)
