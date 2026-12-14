"""Move activities between grading periods and categories. One path for the page and the Assistant.

Extracted from the Activities & mapping page (`routes_course.save_mapping`) so the Course
Assistant saves exactly what the page saves, with the same checks: the period must belong to
this course, the category must exist in it, a special period creates its row on first use, and
no category may end up over its percentage.
"""

from sqlalchemy import update
from sqlmodel import Session, select

from musai.grading import weights
from musai.models import Activity, ActivityUnassigned, Course, GradebookItem, Partial
from musai.sega_periods import SPECIAL_PERIODS, evaluation_label, is_special_period

#: Period choices that are not a Partial row id.
UNASSIGNED = "unassigned"


class MappingError(ValueError):
    """A change the professor can correct: wrong period, wrong category, or over-allocation."""


def apply(sess: Session, course_id: int, wanted: list[tuple[Activity, str, str | None]]) -> set[int]:
    """Apply `[(activity, period choice, category or None)]`; returns the periods it touched.

    A period choice is a Partial id (as text), "unassigned", "" (no period), or a special period
    label such as "EXTRAORDINARIO". A category of None keeps the activity's category when it
    already has a period, else the default. The caller commits.
    """
    # Serialize saves for this course before looking up or creating its special periods.
    sess.execute(update(Course).where(Course.id == course_id).values(id=Course.id))
    setup = weights.settings_for(sess, course_id)
    allowed_categories = {*weights.LABELS, *setup.categories}
    partials = list(sess.exec(select(Partial).where(Partial.course_id == course_id).order_by(Partial.id)))
    by_id = {str(partial.id): partial for partial in partials}
    by_period = {evaluation_label(partial.sega_evaluacion): partial for partial in reversed(partials)}
    checked_periods = set()
    for act, choice, category in wanted:
        if act.course_id != course_id:
            raise MappingError("Choose an activity in this course.")
        if choice == UNASSIGNED or (choice == "" and act.partial_id is not None):
            if sess.get(ActivityUnassigned, act.id) is None:
                sess.add(ActivityUnassigned(activity_id=act.id))
            choice = ""
        chosen = by_id.get(choice)
        if choice in SPECIAL_PERIODS:
            chosen = by_period.get(choice)
            if chosen is None:
                chosen = Partial(course_id=course_id, name=choice, sega_evaluacion=choice,
                                 weight_general=0, weight_special=0, weight_exam=1)
                sess.add(chosen)
                sess.flush()
                by_period[choice] = chosen
        if choice and chosen is None:
            raise MappingError("Choose a grading period from this course.")
        if chosen:
            unassigned = sess.get(ActivityUnassigned, act.id)
            if unassigned is not None:
                sess.delete(unassigned)
        if category is None:
            category = act.category if act.partial_id else weights.DEFAULT
        if category not in allowed_categories:
            raise MappingError("Choose a category from this course.")
        if (chosen and is_special_period(chosen.sega_evaluacion) and act.moodle_modname != weights.LOCAL
                and str(chosen.id) not in setup.periods and category not in setup.categories
                and category != weights.UNASSIGNED):
            category = "exam"
        if (act.partial_id, act.category) != (chosen.id if chosen else None, category):
            checked_periods.update([act.partial_id, chosen.id if chosen else None])
        if act.moodle_modname == weights.LOCAL and category == weights.UNASSIGNED:
            item = sess.get(GradebookItem, act.id)
            if item:
                item.weight_pct = item.bonus_points = None
        act.partial_id = chosen.id if chosen else None
        act.category = category
        sess.add(act)
    sess.flush()
    for period_id in checked_periods - {None}:
        partial = sess.get(Partial, period_id)
        mapped = list(sess.exec(select(Activity).where(Activity.course_id == course_id,
                                                       Activity.partial_id == period_id)))
        if weights.for_period(setup, partial, mapped, sess).has_overallocated_category(mapped):
            raise MappingError("Activity weights exceed the available percentage in a category.")
    return checked_periods - {None}
