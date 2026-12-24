"""Which courses are in MUS+AI: taking them out, bringing them back, and deleting what was saved from them.

The owner found no way to do it (December 23, 2026): "Reset Moodle spaces" only decides where courses are looked for.
Here a course leaves the professor's lists and nothing scheduled in it runs. Moodle and SEGA are never touched, and it
can come back as it was, unless the professor also asked to delete what MUS+AI had saved from it.

A course that is out has no owner (`Course.professor_id`), which every page, tool and background task already reads as
"not yours", so none of them needs to know about this.
"""

import json
from datetime import datetime

from sqlalchemy import Table, and_, delete, or_
from sqlmodel import Session, SQLModel, func, select

from musai import audit, jobs
from musai.models import (Activity, Course, Enrollment, Grade, JobRequest, Partial, PartialGrade, Professor, Student)
from musai.moodle_spaces import course_host

BUSY = "MUS+AI is still working in {group}. Try again when it finishes."
#: What the page says afterwards (`routes_settings`).
OUT, MANY_OUT = "{group} is no longer in MUS+AI.", "{count} courses are no longer in MUS+AI."
BACK, FORGOTTEN = "{group} is back in MUS+AI.", "What MUS+AI had saved from {group} was deleted."
NONE_CHOSEN = "Choose at least one course."
WORDS = (BUSY, OUT, MANY_OUT, BACK, FORGOTTEN, NONE_CHOSEN)


class Busy(Exception):
    """Something is running in one of the courses."""

    def __init__(self, group: str):
        super().__init__(BUSY)
        self.group = group


def removed(sess: Session, professor_id: int) -> list[Course]:
    return list(sess.exec(select(Course).where(Course.removed_by == professor_id).order_by(Course.removed_at.desc(), Course.group_code)))


def left_out(sess: Session, professor_id: int) -> set[tuple[str, str]]:
    """`{(Moodle space, course id there)}` that a refresh must not bring back by itself."""
    return {(course_host(course), str(course.moodle_course_id)) for course in removed(sess, professor_id)}


def saved(sess: Session, course: Course) -> dict[str, int]:
    """How much MUS+AI has from this course: students, grades and activities."""
    def count(model, *where):
        return sess.exec(select(func.count()).select_from(model).where(*where)).one()

    activities = select(Activity.id).where(Activity.course_id == course.id)
    partials = select(Partial.id).where(Partial.course_id == course.id)
    return {"students": count(Enrollment, Enrollment.course_id == course.id),
            "grades": count(Grade, Grade.activity_id.in_(activities)) + count(PartialGrade, PartialGrade.partial_id.in_(partials)),
            "activities": count(Activity, Activity.course_id == course.id)}


def _chats(sess: Session, email: str, course_id: int) -> list[int]:
    """This professor's jobs about one course: the chat's turns, reads, grading runs."""
    rows = sess.exec(select(JobRequest.id, JobRequest.params_json).where(
        JobRequest.requested_by == email, JobRequest.params_json.contains(str(course_id))))
    return [job_id for job_id, params in rows if str(json.loads(params).get("target")) == str(course_id)]


def remove(sess: Session, professor: Professor, course: Course) -> int:
    """Take one of the professor's courses out. Returns how many scheduled tasks it had. Commits."""
    from musai.coursedates import upcoming

    if jobs.course_busy(course.id) or any(
            job["running"] and not job["stale"] and not jobs.interrupted(job) and str(job["params"].get("target")) == str(course.id)
            for job in jobs.recent(owner=professor.email, limit=25)):
        raise Busy(course.group_code)
    planned = [task for task in upcoming.tasks(sess, professor, course) if task.state == "scheduled"]
    for task in planned:  # one at a time, so the date plan forgets them too and none comes back with the course
        problem, _ = upcoming.remove(sess, professor, course, task.key)
        if problem and problem != upcoming.GONE:
            raise Busy(course.group_code)
    course.professor_id, course.removed_by, course.removed_at = None, professor.id, datetime.utcnow()
    sess.add(course)
    audit.log(sess, "course_removed", actor=professor.email, target=f"course:{course.id}", env=course.moodle_env, dry_run=False,
              detail={"group": course.group_code, "scheduled_cancelled": len(planned)})
    sess.commit()
    return len(planned)


def bring_back(sess: Session, professor: Professor, course: Course) -> None:
    """Put a removed course back in the professor's lists, with whatever MUS+AI still has from it. Commits."""
    from musai.mapping import DEFAULT_PARTIALS

    course.professor_id, course.removed_by, course.removed_at = professor.id, None, None
    sess.add(course)
    if sess.exec(select(Partial.id).where(Partial.course_id == course.id)).first() is None:
        for partial in DEFAULT_PARTIALS:
            sess.add(Partial(course_id=course.id, **partial))
    audit.log(sess, "course_brought_back", actor=professor.email, target=f"course:{course.id}", env=course.moodle_env,
              dry_run=False, detail={"group": course.group_code})
    sess.commit()


def _delete_from(sess: Session, table: Table, where) -> None:
    """Delete these rows after every row that points at them, in any table."""
    for child in reversed(SQLModel.metadata.sorted_tables):
        links = [link for link in child.foreign_keys if link.column.table is table]
        if links and child is not table:
            _delete_from(sess, child, or_(*(link.parent.in_(select(link.column).where(where)) for link in links)))
    sess.execute(delete(table).where(where))


def forget(sess: Session, professor: Professor, course: Course) -> None:
    """Delete everything MUS+AI saved from a removed course. Only its name stays, so it can still be brought back.

    The record of what MUS+AI did in Moodle and SEGA stays (`AuditLog`), and so do the backups the professor made. Commits.
    """
    if course.removed_by != professor.id:
        raise ValueError("only a removed course can be forgotten")
    before = saved(sess, course)
    table = Course.__table__
    students = select(Enrollment.student_id).where(Enrollment.course_id == course.id)
    graded = select(Grade.student_id).join(Activity, Activity.id == Grade.activity_id).where(Activity.course_id == course.id)
    known = set(sess.exec(students)) | set(sess.exec(graded))
    for child in reversed(SQLModel.metadata.sorted_tables):
        links = [link for link in child.foreign_keys if link.column.table is table]
        if links:
            _delete_from(sess, child, or_(*(link.parent == course.id for link in links)))
    chats = _chats(sess, professor.email, course.id)
    for start in range(0, len(chats), 500):
        sess.execute(delete(JobRequest).where(JobRequest.id.in_(chats[start:start + 500])))
    _forget_students(sess, known)
    course.gradebook_ingested_at = None
    sess.add(course)
    audit.log(sess, "course_data_deleted", actor=professor.email, target=f"course:{course.id}", env=course.moodle_env,
              dry_run=False, detail={"group": course.group_code, **before})
    sess.commit()


def _forget_students(sess: Session, known: set[int]) -> None:
    """The students of a forgotten course who are in no other."""
    table = Student.__table__
    links = [link.parent for other in SQLModel.metadata.sorted_tables for link in other.foreign_keys if link.column.table is table]
    listed = sorted(known)
    for start in range(0, len(listed), 500):
        some = listed[start:start + 500]
        sess.execute(delete(Student).where(and_(Student.id.in_(some), *(
            ~select(column).where(column == table.c.id).exists() for column in links))))
