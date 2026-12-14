"""Saved Activities and Grading filters for a professor's course."""

import hmac
from urllib.parse import urlencode

from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from musai.config import settings
from musai.grading import methods, queue, status
from musai.models import CourseActivityView


def csrf(professor_id, course_id, tab):
    message = f"activity-view:{professor_id}:{course_id}:{tab}".encode()
    return hmac.digest(settings.session_secret.encode(), message, "sha256").hex()


def values(source, *, tab="activities"):
    filters = {}
    for key in queue.GRADER_FILTERS if tab == "grader" else queue.FILTERS:
        value = source.get(key, "")
        filters[key] = value.strip()[:150] if isinstance(value, str) else ""
    if filters["sort"] not in queue.SORTS:
        filters["sort"] = "name"
    return filters


def load(sess, professor_id, course_id, tab, source):
    fields = queue.GRADER_FILTERS if tab == "grader" else queue.FILTERS
    if any(key in source for key in fields):
        return values(source, tab=tab)
    saved = sess.get(CourseActivityView, (professor_id, course_id, tab))
    return values(saved.filters if saved else {}, tab=tab)


def save(sess, professor_id, course_id, tab, filters):
    insert = sqlite_insert if sess.get_bind().dialect.name == "sqlite" else postgresql_insert
    statement = insert(CourseActivityView).values(professor_id=professor_id, course_id=course_id,
                                                  tab=tab, filters=filters)
    sess.execute(statement.on_conflict_do_update(index_elements=["professor_id", "course_id", "tab"],
                                                 set_={"filters": filters}))
    sess.commit()


def context(professor, course, tab, records, filters):
    periods = {row["period"] for row in records if row["period"]}
    categories = {row["category"] for row in records if row["category"]}
    category_names = {row["category"]: row["category_name"] for row in records if row.get("category_name")}
    if filters.get("period"):
        periods.add(filters["period"])
    periods.discard(queue.UNASSIGNED_PERIOD)
    if filters.get("category"):
        categories.add(filters["category"])
    return {"filters": filters, "filter_tab": tab, "filter_methods": methods.LABELS,
            "filter_periods": [queue.UNASSIGNED_PERIOD, *sorted(periods)], "filter_categories": sorted(categories),
            "category_names": category_names,
            "unassigned_period": queue.UNASSIGNED_PERIOD,
            "grading_status_labels": status.STATE_LABELS,
            "filter_csrf": csrf(professor.id, course.id, tab)}


def url(course_id, tab, filters, **params):
    query = urlencode({**filters, **params})
    return f"/courses/{course_id}/{tab}?{query}"
