"""What a course page needs to switch to another course: the professor's permitted courses.

Templates call `course_choices()` once, usually as `{% set choices = course_choices() %}` in the
course layout. It reads the `request` and `course` the page already has. The list is the cockpit's
own rule for one period: the signed-in professor's courses in the period of the course on
screen, with Capacitación only for a professor who has access to it. Never anyone else's course.
"""

from jinja2 import pass_context
from sqlmodel import Session

from musai import workspace_tabs
from musai.db import engine
from musai.models import Course, Professor, Semester
from musai.moodle_spaces import capacitacion_access, course_host
from musai.professors import by_email, courses_owned_by
from musai.semesters import semester_label
from musai.web.language import current


def choices_for(sess: Session, professor: Professor | None, course: Course | None, *, lang: str = "es") -> list[dict]:
    """The courses `professor` may switch to from `course`, ordered by group code."""
    if professor is None or course is None or course.professor_id != professor.id:
        return []
    allowed = capacitacion_access(professor, sess)
    semester = sess.get(Semester, course.semester_id) if course.semester_id else None
    label = semester_label(semester.name, lang) if semester else ""
    return [{
        "id": other.id, "subject": other.subject, "group_code": other.group_code,
        "semester_label": label, "moodle_space": course_host(other),
        "catalog_only": other.catalog_only, "url": f"/courses/{other.id}",
    } for other in courses_owned_by(sess, professor.id, semester_id=course.semester_id)
        if other.moodle_env != "staging" or allowed]


@pass_context
def course_choices(context, course: Course | None = None) -> list[dict]:
    """`choices_for` the signed-in professor and the page's course. Empty when signed out."""
    from musai.web import auth

    request = context.get("request")
    course = course if course is not None else context.get("course")
    user = auth.current_user(request) if request is not None else None
    if not user or not isinstance(course, Course):
        return []
    with Session(engine, expire_on_commit=False) as sess:
        return choices_for(sess, by_email(sess, user["email"]), course, lang=current(request))


@pass_context
def shown_tabs(context) -> tuple[str, ...]:
    """The optional course tabs the signed-in professor turned on (`musai/workspace_tabs.py`)."""
    from musai.web import auth

    request = context.get("request")
    user = auth.current_user(request) if request is not None else None
    if not user:
        return ()
    with Session(engine) as sess:
        professor = by_email(sess, user["email"])
        return workspace_tabs.shown(sess, professor.id) if professor else ()
