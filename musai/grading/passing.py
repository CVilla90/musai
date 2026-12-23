"""What a course is passed with. Across UACH: 7 in undergraduate programs, 8 in graduate ones (the owner, December
23, 2026). A course is graduate when its Moodle name says so, or when the professor says so on Overview.

Every count, filter, color and answer about who passes asks here. A 7 written anywhere else is wrong for a master's.
"""

import re

from sqlmodel import select

from musai.models import Course, CourseProgram
from musai.sega_periods import normalized

UNDERGRADUATE, GRADUATE = 7.0, 8.0
#: Not "especialidad": "Inglés de especialidad" is an undergraduate subject.
_GRADUATE = re.compile(r"\b(?:pos(?:t)?grados?|maestrias?|doctorados?)\b", re.I)


def is_graduate(sess, course) -> bool:
    """The professor's own choice, or else what the course's names say."""
    chosen = sess.get(CourseProgram, course.id)
    if chosen is not None:
        return chosen.graduate
    names = " ".join(name for name in (course.moodle_fullname, course.subject, course.cycle) if name)
    return bool(_GRADUATE.search(normalized(names)))


def mark(sess, course) -> float:
    """The lowest passing grade of this course, 0 to 10."""
    return GRADUATE if is_graduate(sess, course) else UNDERGRADUATE


def choose(sess, course_id: int, graduate: bool) -> None:
    """Keep what the professor said about this course. The caller commits."""
    record = sess.get(CourseProgram, course_id) or CourseProgram(course_id=course_id, graduate=graduate)
    record.graduate = graduate
    sess.add(record)


def inherit(sess, course) -> None:
    """A new course starts with what its professor said about that subject before, so nobody corrects the same
    subject every term. When their own choices for it disagree, the name decides. The caller commits."""
    said = {choice.graduate for choice, subject in sess.exec(
        select(CourseProgram, Course.subject).join(Course, Course.id == CourseProgram.course_id)
        .where(Course.professor_id == course.professor_id, Course.id != course.id))
        if normalized(subject) == normalized(course.subject)}
    if len(said) == 1:
        choose(sess, course.id, said.pop())
