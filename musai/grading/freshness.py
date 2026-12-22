"""Whether a saved partial grade is still what today's marks give.

`PartialGrade` is saved when a period is computed. A later import, a mark graded with AI, or an activity moved
to another period changes what it should be, and nothing touches the saved row. Without this check yesterday's
grades could reach SEGA with every other check green (the December 22, 2026 review reproduced it).

It recomputes and compares, so it needs no list of the ways a mark can change.
"""

import json

from sqlmodel import select

from musai.grading import gradebook_changes, weights
from musai.grading.engine import ActivityResult, pct_to_10
from musai.models import Activity, Enrollment, PartialGrade

_CLOSE = 1e-6


def _payload(grade) -> dict:
    try:
        saved = json.loads(grade.components_json)
    except (TypeError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def matches(grade, binding, exact, bonus) -> bool:
    """The saved row was computed with these weights and gives this exact grade and earned bonus."""
    if exact is None or not weights.matches_computation(grade, binding):
        return False
    try:
        saved_bonus = float(_payload(grade).get("gradebook_bonus") or 0)
    except (TypeError, ValueError):
        return False
    return abs(grade.value_0_10 - exact) < _CLOSE and abs(saved_bonus - bonus) < _CLOSE


EMPTY = "{category} is worth {share}% of {period} and has no activities, so every grade comes out lower."
IDLE = "{names} counts for nothing in {period}: its category has no weight."
IDLE_MANY = "{names} count for nothing in {period}: their categories have no weight."
FIX = "Ask to change the weights of {period}, for example “exam 40%, homework 60%”, then recompute it."
WORDS = (EMPTY, IDLE, IDLE_MANY, FIX)


def say(gap: tuple[str, dict], lang: str = "en") -> str:
    """One of `gaps`' sentences in this language, the built-in category names included."""
    from musai import i18n

    text, values = gap
    return i18n.translate(text, lang, **{key: i18n.translate(value, lang) if key == "category" else value
                                         for key, value in values.items()})


def gaps(sess, partial) -> list[tuple[str, dict]]:
    """Weights that make this period's grades wrong: `(sentence, its values)`, empty when all is well."""
    activities = list(sess.exec(select(Activity).where(Activity.course_id == partial.course_id,
                                                       Activity.partial_id == partial.id)))
    setup = weights.settings_for(sess, partial.course_id)
    if not activities and str(partial.id) not in setup.periods:
        return []
    plan, names = weights.for_period(setup, partial, activities, sess), weights.labels_for(setup)
    empty, idle = plan.gaps(activities)
    found = [(EMPTY, {"category": names.get(key, key), "period": partial.name, "share": f"{plan.shares[key] * 100:g}"})
             for key in empty]
    if idle:
        listed = ", ".join(f"“{activity.name}”" for activity in idle[:4]) + ("…" if len(idle) > 4 else "")
        found.append((IDLE if len(idle) == 1 else IDLE_MANY, {"names": listed, "period": partial.name}))
    return found


def outdated(sess, partial) -> set[int]:
    """The enrolled students whose saved grade in this period is not what computing it now would give."""
    activities = list(sess.exec(select(Activity).where(Activity.course_id == partial.course_id,
                                                       Activity.partial_id == partial.id)))
    setup = weights.settings_for(sess, partial.course_id)
    grades = sess.exec(select(PartialGrade).join(Enrollment, Enrollment.student_id == PartialGrade.student_id).where(
        PartialGrade.partial_id == partial.id, Enrollment.course_id == partial.course_id)).all()
    if not activities and str(partial.id) not in setup.periods:
        # No activity here: a total typed or imported on its own is as good as ever, a computed one is not.
        return {grade.student_id for grade in grades if _payload(grade)}
    plan = weights.for_period(setup, partial, activities, sess)
    binding = plan.binding(activities)
    imported, edits = gradebook_changes.grade_state(sess, [activity.id for activity in activities])
    old = set()
    for grade in grades:
        results = [ActivityResult(activity_id=activity.id, category=activity.category, name=activity.name,
                                  value_pct=gradebook_changes.current(imported, edits, grade.student_id, activity.id)[0])
                   for activity in activities]
        total = plan.breakdown(results, binding=binding)[0]
        exact = pct_to_10(total) if total is not None else None
        if not matches(grade, binding, exact, plan.earned_bonus(results)):
            old.add(grade.student_id)
    return old
