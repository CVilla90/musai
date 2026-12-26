"""The marks a grading period still doesn't have, before it is closed.

The grade engine counts an empty mark as 0. That is right for work nobody handed in, and wrong for work that was
handed in and nobody graded: both look the same in the total. Moodle does the opposite, it leaves empty marks out, so
a student with one task done can show a 10 there. This says which marks are empty before the period's grades are
saved or go to SEGA. It reads only what MUS+AI has, calls no AI and changes nothing.
"""

from __future__ import annotations

from sqlmodel import select

from musai.grading import gradebook_changes, status, weights
from musai.models import Activity, ActivityGradingStatus, Course, Enrollment, Student

SHOWN = 8
NAMES = 4

TITLE = "**{count} empty marks count as 0 in {period}:**"
TITLE_ONE = "**1 empty mark counts as 0 in {period}:**"
NOBODY = "**{name}**: nobody has a mark, so every grade comes out lower"
SOME = "**{name}**: {students}"
MORE_STUDENTS = "{students} and {count} more"
WAITING = "{count} handed in and not graded yet. Grade them first"
WAITING_ONE = "1 handed in and not graded yet. Grade it first"
MORE = "and {count} more activities"
MOODLE = "Moodle leaves empty marks out, so its own average can look higher than this one. I can ask Moodle to count them too."
WORDS = (TITLE, TITLE_ONE, NOBODY, SOME, MORE_STUDENTS, WAITING, WAITING_ONE, MORE, MOODLE)


def find(sess, partial) -> list[dict]:
    """Each activity that counts in this period and has an empty mark: `{id, name, students, everyone, waiting}`.

    `waiting` is the work handed in and not graded at Moodle's last status check, 0 when it was never checked. A quiz
    counts attempts there, so it never says more than the empty marks.
    An activity that counts for nothing, or only adds bonus points, lowers nobody's grade and is left out.
    """
    activities = list(sess.exec(select(Activity).where(Activity.course_id == partial.course_id,
                                                       Activity.partial_id == partial.id).order_by(Activity.id)))
    students = list(sess.exec(select(Student).join(Enrollment).where(Enrollment.course_id == partial.course_id)
                              .order_by(Student.full_name)))
    if not activities or not students:
        return []
    plan = weights.for_period(weights.settings_for(sess, partial.course_id), partial, activities, sess)
    share = plan.coefficients(activities)
    imported, edits = gradebook_changes.grade_state(sess, [activity.id for activity in activities])
    course = sess.get(Course, partial.course_id)
    checked = {row.activity_id: row for row in sess.exec(select(ActivityGradingStatus).where(
        ActivityGradingStatus.activity_id.in_([activity.id for activity in activities])))}
    found = []
    for activity in activities:
        if share[activity.id] <= 1e-9:
            continue
        empty = [student.full_name for student in students
                 if gradebook_changes.current(imported, edits, student.id, activity.id)[0] is None]
        if not empty:
            continue
        row = checked.get(activity.id)
        fits = row and status.binding(course, activity) == (row.moodle_host, row.moodle_course_id, row.moodle_cmid, row.moodle_modname)
        found.append({"id": activity.id, "name": activity.name, "students": empty, "everyone": len(empty) == len(students),
                      "waiting": min(max(row.submitted - row.graded, 0), len(empty)) if fits else 0})
    return sorted(found, key=lambda item: (not item["waiting"], not item["everyone"], -len(item["students"])))


def lines(found: list[dict], period: str, lang: str, *, moodle: bool = True) -> list[str]:
    """`find`'s answer for a chat card, empty when nothing is missing."""
    from musai import i18n

    def t(text, **params):
        return i18n.translate(text, lang, **params)

    if not found:
        return []
    count = sum(len(item["students"]) for item in found)
    out = ["⚠️ " + (t(TITLE_ONE, period=period) if count == 1 else t(TITLE, count=count, period=period))]
    for item in found[:SHOWN]:
        names = ", ".join(item["students"][:NAMES])
        if len(item["students"]) > NAMES:
            names = t(MORE_STUDENTS, students=names, count=len(item["students"]) - NAMES)
        line = t(NOBODY, name=item["name"]) if item["everyone"] else t(SOME, name=item["name"], students=names)
        if item["waiting"]:
            line += ". " + (t(WAITING_ONE) if item["waiting"] == 1 else t(WAITING, count=item["waiting"]))
        out.append(f"- {line}.")
    if len(found) > SHOWN:
        out.append("- " + t(MORE, count=len(found) - SHOWN))
    return [*out, "", t(MOODLE)] if moodle else out


def brief(found: list[dict]) -> list[dict]:
    """The same for the assistant's answers: counts, and names only when a few are missing."""
    return [{"activity": item["name"], "empty_marks": len(item["students"]),
             **({"nobody_has_a_mark": True} if item["everyone"] else {"students": item["students"][:12]}),
             **({"handed_in_not_graded": item["waiting"]} if item["waiting"] else {})} for item in found[:20]]
