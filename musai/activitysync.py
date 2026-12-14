"""Read Moodle's activity inventory and reconcile it with the local course."""

import logging

from playwright.sync_api import TimeoutError as BrowserTimeout
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from musai import activitymap, jobs
from musai.automation.credentials import CredentialsMissing, resolve_for_professor
from musai.coursedates import store as dates_store
from musai.coursedates.discover import read_course_structure
from musai.models import Activity, Course, Professor
from musai.moodle_spaces import CAPACITACION, PORTAL, capacitacion_access, course_host, source_host

_log = logging.getLogger(__name__)


class SyncError(RuntimeError):
    """A course inventory could not be confirmed."""

    def __init__(self, message, *, code="activity_inventory_unverified"):
        super().__init__(message)
        self.code = code


def receipt(course, job_id, *, required_ids=()):
    return {
        "status": "pending", "job_id": job_id, "course_id": course.id,
        "moodle_id": str(course.moodle_course_id or ""), "moodle_host": course_host(course),
        "required_ids": sorted({str(value) for value in required_ids}),
    }


def matches(course, sync):
    return (sync["course_id"], sync["moodle_id"], sync["moodle_host"]) == (
        course.id, str(course.moodle_course_id or ""), course_host(course),
    )


def read(course, professor, *, on_step, grading_targets=None):
    host = course_host(course)
    if course.catalog_only and not host:
        raise SyncError("The course's Moodle space is unavailable.")
    if course.moodle_env == "staging" and not capacitacion_access(professor):
        raise SyncError("The Capacitación workspace is unavailable.")
    if not course.moodle_course_id:
        raise SyncError("This course has no Moodle course ID. Refresh your courses first.")
    identity = resolve_for_professor(professor)
    on_step(f"Opening {course.group_code} in Moodle…")
    return read_course_structure(course.moodle_course_id, headless=True, identity=identity,
                                 on_step=on_step, prefer_native=True, grading_settings=True,
                                 grading_targets=grading_targets,
                                 direct_host="" if host == PORTAL else host)


def _selected_snapshot(previous, snapshot, targets):
    """Update selected Moodle modules inside the last course-wide structure."""
    if not previous or previous.get("moodle_host") != snapshot.get("moodle_host"):
        return snapshot
    sections = {section["section"]: {**section, "activities": [item for item in section["activities"]
                                                               if str(item.get("cmid")) not in targets]}
                for section in previous["sections"]}
    for section in snapshot["sections"]:
        items = [item for item in section["activities"] if str(item.get("cmid")) in targets]
        if items:
            stored = sections.setdefault(section["section"], {**section, "activities": []})
            stored["activities"].extend(items)
    ordered = [sections[number] for number in sorted(sections)]
    tabs = [{"section": section["section"], "label": section["name"], "hidden": section.get("hidden", False)}
            for section in ordered]
    return {**previous, "sections": ordered, "tabs": tabs}


def persist(engine, professor_id, sync, snapshot):
    """Save the course structure and local activities in one serialized transaction."""
    observed_host = source_host(snapshot.get("moodle_host"))
    if (str(snapshot.get("idc")) != sync["moodle_id"] or observed_host in ("", PORTAL)
            or (observed_host == CAPACITACION and sync["moodle_host"] != CAPACITACION)
            or (sync["moodle_host"] and observed_host != sync["moodle_host"])):
        raise SyncError("Moodle returned a different course or space.")
    sections = snapshot.get("sections")
    if not sections:
        raise SyncError("Moodle did not return the course sections.")
    present = {str(item["cmid"]) for section in sections for item in section["activities"] if item.get("cmid")}
    if not set(sync["required_ids"]) <= present:
        raise SyncError("Moodle did not list all activities verified by this request.")
    with Session(engine) as sess:
        if engine.dialect.name == "sqlite":
            sess.connection().exec_driver_sql("BEGIN IMMEDIATE")
        course = sess.exec(select(Course).where(
            Course.id == sync["course_id"], Course.professor_id == professor_id,
        ).with_for_update()).first()
        if (course is None or not matches(course, sync)
                or (course.moodle_env == "staging"
                    and not capacitacion_access(sess.get(Professor, professor_id), sess))):
            raise SyncError("The selected course changed or is unavailable.")
        activity_ids = sync.get("activity_ids")
        previous = None
        if activity_ids is not None:
            activity_ids = set(activity_ids)
            rows = list(sess.exec(select(Activity).where(Activity.course_id == course.id)))
            targets = activitymap.moodle_targets(activitymap.activities_in(snapshot), rows, activity_ids)
            if not targets:
                raise SyncError("Moodle did not match any selected activities. Review their activity mapping.")
            previous = dates_store.snapshot(sess, course.id)
        result = activitymap.import_activities(sess, course, snapshot, commit=False, activity_ids=activity_ids)
        if activity_ids is not None:
            snapshot = _selected_snapshot(previous, snapshot, targets)
            result["identity_conflicts"] = sorted(set(result["identity_conflicts"]) |
                                                  set((previous or {}).get("identity_conflicts", [])))
            present = targets
        dates_store.save_snapshot(sess, course.id, {**snapshot, "identity_conflicts": result["identity_conflicts"]},
                                  commit=False, update_read_at=activity_ids is None or not previous)
        sess.commit()
    return {**sync, "status": "synced", "inventory_count": len(present), **result}


def after_write(engine, job_id, professor_id, course, snapshot_loader, *, required_ids=()):
    """A failed local sync must be retryable independently of an already-verified write."""
    pending = receipt(course, job_id, required_ids=required_ids)
    try:
        jobs.update(job_id, step="Syncing Activities from Moodle…", result={"activity_sync": pending})
        return persist(engine, professor_id, pending, snapshot_loader())
    except Exception as exc:
        _log.warning("Activity sync pending for job %s (%s)", job_id, type(exc).__name__)
        return pending


def import_result(engine, professor, sync, *, on_step):
    """Run the read-only import shared by the manual refresh and sync retries."""
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, sync["course_id"])
        if course is None or course.professor_id != professor.id or not matches(course, sync):
            raise SyncError("The selected course changed or is unavailable.")
        activity_ids = sync.get("activity_ids")
        options = {}
        if activity_ids is not None:
            selected = set(activity_ids)
            rows = list(sess.exec(select(Activity).where(Activity.course_id == course.id)))
            options["grading_targets"] = lambda snapshot: activitymap.moodle_targets(
                activitymap.activities_in(snapshot), rows, selected)
    try:
        return persist(engine, professor.id, sync, read(course, professor, on_step=on_step, **options))
    except (SQLAlchemyError, CredentialsMissing, SyncError):
        raise
    except BrowserTimeout:
        _log.warning("Moodle inventory read timed out for course %s", course.id)
        raise SyncError("Moodle timed out while reading the course. Try Read the course again.",
                        code="moodle_inventory_timeout") from None
    except Exception as exc:
        # Browser errors can include authenticated URLs. Keep the private request out of jobs.
        _log.warning("Moodle inventory read failed for course %s (%s)", course.id, type(exc).__name__)
        raise SyncError("Moodle did not return a complete activity inventory.") from None
