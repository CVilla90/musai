"""Run the professor's confirmed grading schedule against the selected Moodle course."""

from datetime import datetime
import json
import logging

from sqlalchemy import update
from sqlmodel import Session, select

from musai import jobs
from musai.automation import browser_flags
from musai.coursedates.late_windows import _local, _utc
from musai.db import engine
from musai.grading import automatic, queue, sega_preview
from musai.grading.ingest import protected_activity_ids
from musai.grading.weights import UNASSIGNED
from musai.models import (Course, CourseSchedule, JobRequest, LateActivityWindow, Partial,
                          Professor, ScheduledGradingRun)
from musai.moodle_spaces import course_host
from musai.sega_periods import evaluation_label, is_special_period

LOG = logging.getLogger(__name__)
QUEUE_KIND = "activity_grading_queue"
#: A run that grades one activity on its own (task 23 step 6C) has the phase "activity:<cmid>": the unique
#: key (period, phase, due time) then holds two activities of one period due at the same minute.
ACTIVITY_PHASE = "activity:"


def activity_cmid(phase):
    """The cmid a one-activity run grades, or None for a period's run."""
    return phase[len(ACTIVITY_PHASE):] if phase.startswith(ACTIVITY_PHASE) else None


def local_time(utc):
    return _local(utc).strftime("%Y-%m-%d %H:%M")


def _binding(row):
    activity = row["activity"]
    return [activity.id, str(activity.moodle_cmid), activity.moodle_modname, row["action"]]


def planned_runs(sess, course, schedule, period_keys, plan, late):
    if not schedule.scheduled_grading:
        return []
    rows = queue.rows(sess, course.id)
    protected = protected_activity_ids(sess, course.id)
    open_windows = {window.activity_id: window for window in sess.exec(select(LateActivityWindow).where(
        LateActivityWindow.course_id == course.id, LateActivityWindow.state == "open",
        LateActivityWindow.closes_at > datetime.utcnow()))}
    writes = {act.cmid for act in plan.writable}
    runs = []
    for partial_id, key in period_keys.items():
        window = schedule.windows.get(key)
        if window is None or (schedule.grading_periods is not None and key not in schedule.grading_periods):
            continue
        partial = sess.get(Partial, partial_id)
        selected = [row for row in rows if row["activity"].partial_id == partial_id
                    and row["activity"].id not in protected and row["activity"].category != UNASSIGNED
                    and row["action"] in {"draft", "check"} and row["activity"].moodle_cmid]
        if not selected:
            continue
        late_items = {str(row["activity"].id): late[row["activity"].id]["close"]
                      for row in selected if row["activity"].id in late}
        if (window.late or schedule.late).enabled:
            for row in selected:
                activity = row["activity"]
                opened = open_windows.get(activity.id)
                if (opened and opened.professor_id == course.professor_id and opened.due_at == _utc(window.closes)
                        and opened.scope["cmid"] == str(activity.moodle_cmid)
                        and opened.scope["host"] == course_host(course)
                        and opened.scope["course"] == str(course.moodle_course_id)):
                    late_items[str(activity.id)] = opened.scope["close"]
        scopes = {
            "course": str(course.moodle_course_id), "host": course_host(course), "semester": course.semester_id,
            "evaluation": evaluation_label(partial.sega_evaluacion),
            "activities": sorted(_binding(row) for row in selected), "forum_drafts": True,
            "verified_dates": sorted(str(row["activity"].moodle_cmid) for row in selected
                                     if str(row["activity"].moodle_cmid) in writes),
        }
        if is_special_period(partial.sega_evaluacion):
            special_preview = sega_preview.periods(sess, course, [partial], [row["activity"] for row in selected])[0]
            scopes["registered"] = sorted(student["matricula"] for student in special_preview["students"])
        dates = [("original", window.closes, scopes)]
        if late_items:
            late_scope = scopes | {"late_activities": late_items}
            dates.append(("extension", max(datetime.fromisoformat(end) for end in late_items.values()), late_scope))
        for phase, due, scope in dates:
            runs.append({"partial_id": partial.id, "phase": phase, "due_at": _utc(due).isoformat(),
                         "original_deadline": window.closes.isoformat(), "scope": scope,
                         "auto_sega": schedule.auto_sega})
    return runs + _activity_runs(sess, course, schedule, period_keys, rows, protected, writes)


def _activity_runs(sess, course, schedule, period_keys, rows, protected, writes):
    """One run per activity graded on its own: at its close, or later at the time asked. It grades work
    sent by the close (late work stays with the late window), never saves to SEGA, and skips special exams
    and activities MUS+AI cannot grade on its own."""
    from musai.coursedates.editor import PERIODS, edges

    partial_of = {key: partial_id for partial_id, key in period_keys.items()}
    runs = []
    for cmid, choice in schedule.graded_activities.items():
        window, partial_id = schedule.windows.get(choice.period), partial_of.get(choice.period)
        if window is None or partial_id is None or choice.period in PERIODS[3:]:
            continue
        found = [row for row in rows if str(row["activity"].moodle_cmid) == cmid
                 and row["activity"].partial_id == partial_id and row["activity"].id not in protected
                 and row["activity"].category != UNASSIGNED and row["action"] in {"draft", "check"}]
        if len(found) != 1:
            continue
        activity = found[0]["activity"]
        own = schedule.activities.get(cmid)
        closes = own.closes if own and own.period == choice.period else edges(window, activity.category == "exam")[1]
        due = choice.at or closes
        if not due or (closes and due < closes):
            continue
        partial = sess.get(Partial, partial_id)
        scope = {"course": str(course.moodle_course_id), "host": course_host(course), "semester": course.semester_id,
                 "evaluation": evaluation_label(partial.sega_evaluacion), "activities": [_binding(found[0])], "forum_drafts": True,
                 "verified_dates": [cmid] if cmid in writes else [], "closes": _utc(closes or due).isoformat()}
        runs.append({"partial_id": partial_id, "phase": ACTIVITY_PHASE + cmid, "due_at": _utc(due).isoformat(),
                     "original_deadline": (closes or due).isoformat(), "scope": scope, "auto_sega": False})
    return runs


def cancel_pending(sess, course_id):
    sess.execute(update(ScheduledGradingRun).where(
        ScheduledGradingRun.course_id == course_id, ScheduledGradingRun.state == "scheduled"
    ).values(state="cancelled"))


def arm(sess, course, runs, verified):
    now = datetime.utcnow()
    for run in runs:
        due = datetime.fromisoformat(run["due_at"])
        if due <= now or not set(run["scope"]["verified_dates"]) <= verified:
            continue
        previous = sess.exec(select(ScheduledGradingRun).where(ScheduledGradingRun.partial_id == run["partial_id"],
                             ScheduledGradingRun.phase == run["phase"], ScheduledGradingRun.due_at == due)).first()
        settings = {**run, "due_at": due, "original_deadline": datetime.fromisoformat(run["original_deadline"])}
        if previous is None:
            sess.add(ScheduledGradingRun(course_id=course.id, professor_id=course.professor_id, **settings))
        elif previous.state == "cancelled":
            previous.state = "scheduled"
            previous.professor_id = course.professor_id
            previous.scope = settings["scope"]
            previous.auto_sega = settings["auto_sega"]
            previous.original_deadline = settings["original_deadline"]


def _enabled(sess, course):
    row = sess.exec(select(CourseSchedule).where(CourseSchedule.course_id == course.id)).first()
    if not row:
        return {}
    return json.loads(row.data_json).get("date_editor") or {}


def _targets(sess, course, partial, run):
    if (not partial or partial.course_id != course.id or course.professor_id != run.professor_id
            or (str(course.moodle_course_id), course_host(course), course.semester_id,
                evaluation_label(partial.sega_evaluacion)) !=
            (run.scope["course"], run.scope["host"], run.scope["semester"], run.scope["evaluation"])):
        raise ValueError("The course or evaluation changed after the grading run was scheduled.")
    protected = protected_activity_ids(sess, course.id)
    one = activity_cmid(run.phase)
    rows = {row["activity"].id: row for row in queue.rows(sess, course.id)
            if row["activity"].partial_id == partial.id and row["activity"].id not in protected
            and row["activity"].category != UNASSIGNED and row["activity"].moodle_cmid
            and row["action"] in {"draft", "check"} and (one is None or str(row["activity"].moodle_cmid) == one)}
    if "forum_drafts" not in run.scope:
        # Planned before MUS+AI drafted forum grades (December 21, 2026): that run never included the forum.
        rows = {key: row for key, row in rows.items()
                if row["activity"].moodle_modname != "forum" or row["action"] != "draft"}
    scheduled = run.scope["activities"]
    if sorted(_binding(row) for row in rows.values()) != scheduled:
        raise ValueError("An activity changed after the grading run was scheduled.")
    if is_special_period(partial.sega_evaluacion):
        preview = sega_preview.periods(sess, course, [partial], [row["activity"] for row in rows.values()])[0]
        roster = sorted(student["matricula"] for student in preview["students"])
        if not roster or roster != run.scope.get("registered"):
            raise ValueError("Refresh and review the special exam registrations before grading.")
    return [rows[item[0]] for item in scheduled]


def _grade_options(sess, run, rows):
    one = activity_cmid(run.phase) is not None
    if run.phase == "original" or one:
        # One activity graded on its own takes the work sent by its close, even when graded later.
        closes = datetime.fromisoformat(run.scope["closes"]) if one else run.due_at
        options = {}
        for row in rows:
            if row["action"] != "draft":
                continue
            activity = row["activity"]
            options[activity.id] = ({"closes_at": closes} if activity.moodle_modname == "quiz"
                                    else {"submission_interval": (None, closes)})
            if "registered" in run.scope:
                options[activity.id]["allowed_matriculas"] = set(run.scope["registered"])
        return options
    options = {}
    for activity_id, closes in run.scope["late_activities"].items():
        window = sess.get(LateActivityWindow, int(activity_id))
        if (not window or window.state != "open" or window.opened_at is None
                or window.closes_at != _utc(datetime.fromisoformat(closes))):
            raise ValueError("A scheduled late window did not open or its dates changed.")
        options[int(activity_id)] = {"submission_interval": (window.due_at, window.closes_at)}
    return options


def _result_for_run(job_id, run_id):
    from musai.automation.credentials import CredentialsMissing, resolve_for_professor
    from musai.web.routes_course import _gradebook_work
    from musai.web.routes_partial import _persist, _preserve_curve

    with Session(engine, expire_on_commit=False) as sess:
        run = sess.get(ScheduledGradingRun, run_id)
        course = sess.get(Course, run.course_id)
        professor = sess.get(Professor, run.professor_id)
        partial = sess.get(Partial, run.partial_id)
        if not course or not professor or not _enabled(sess, course).get("scheduled_grading"):
            raise ValueError("Scheduled grading is off or the course is no longer available.")
        rows = _targets(sess, course, partial, run)
        options = _grade_options(sess, run, rows)
        one = activity_cmid(run.phase) is not None
        originals_only = run.phase == "original" or one
        grading_rows = rows if originals_only else [row for row in rows if row["activity"].id in options]
        if any(row["action"] == "draft" for row in grading_rows):
            try:
                identity = resolve_for_professor(professor)
            except CredentialsMissing:
                raise ValueError("Save your Moodle login in Settings and try again.") from None
        else:
            identity = None
    ids = [row["activity"].id for row in rows]

    def import_grades(selected, **kwargs):
        return _gradebook_work(job_id, professor.id, course.id, selected, **kwargs)

    result = automatic.run(engine, job_id, professor, course, grading_rows,
                           {str(row["activity"].id): {"state": "changed"} for row in grading_rows},
                           identity, "", import_grades, draft_options=options)
    if any(info.get("unavailable") or info.get("state") not in {"no_pending", "gradebook", "moodle_captured"}
           for info in result.get("activities", {}).values()):
        return result | {"ok": False, "error": "Some Moodle marks need review before this run can continue."}
    jobs.update(job_id, step="Checking the activity in Gradebook…" if one else "Checking the complete period in Gradebook…")
    captured = import_grades(ids)
    if not captured.get("ok") or set(captured.get("matched_activity_ids", ())) != set(ids):
        return result | {"ok": False, "error": "Moodle could not verify the complete Gradebook capture."}
    with Session(engine, expire_on_commit=False) as sess:
        sess.execute(update(Course).where(Course.id == course.id).values(id=Course.id))
        live_course = sess.get(Course, course.id)
        live_partial = sess.get(Partial, partial.id)
        if not live_course:
            raise ValueError("The selected course is no longer available.")
        _targets(sess, live_course, live_partial, run)
        # One activity is not a period's result: its totals wait for the period (and SEGA never sees it).
        if not one and not is_special_period(live_partial.sega_evaluacion):
            _persist(sess, live_course, live_partial, mode_setter=_preserve_curve, skip_unmarked=True)
        sega_enabled = _enabled(sess, live_course).get("auto_sega")
        sess.commit()
    if run.auto_sega and sega_enabled and not one:
        jobs.update(job_id, step="Verifying the scheduled grades and original deadline in SEGA…")
        sega = _upload(run, live_course, professor)
        result["sega"] = sega
        result["ok"] = bool(sega.get("ok") and sega.get("outcome") == "saved")
        if not result["ok"]:
            result["error"] = "The SEGA save needs review."
    return result


def _upload(run, course, professor):
    from musai.automation import credentials, sega_writer

    with Session(engine) as sess:
        previous = None
        if run.phase == "extension":
            initial = sess.exec(select(ScheduledGradingRun).where(
                ScheduledGradingRun.partial_id == run.partial_id, ScheduledGradingRun.phase == "original",
                ScheduledGradingRun.original_deadline == run.original_deadline)).first()
            if initial and initial.auto_sega and not initial.sega_values:
                raise ValueError("Verify the original scheduled SEGA save before applying extension marks.")
            previous = initial.sega_values if initial else None
        operation = sega_writer.scheduled_operation(sess, course, run.partial_id, run.original_deadline.date(),
                                                    registered=run.scope.get("registered"))
    try:
        identity = credentials.resolve_for_professor(professor, system="sega")
    except credentials.CredentialsMissing:
        raise ValueError("Save your SEGA login in Settings and try again.") from None
    def before_save():
        with Session(engine) as sess:
            current = sess.get(Course, course.id)
            if (not current or current.professor_id != professor.id or not _enabled(sess, current).get("auto_sega")
                    or operation != sega_writer.scheduled_operation(
                        sess, current, run.partial_id, run.original_deadline.date(), registered=run.scope.get("registered"))):
                raise sega_writer.SaveRefused("The Gradebook or the SEGA schedule changed before saving.")

    outcome = sega_writer.save_scheduled(operation, identity=identity, actor=professor.email,
                                         replacement_baseline=previous, before_save=before_save)
    if outcome.get("outcome") == "saved":
        with Session(engine) as sess:
            record = sess.get(ScheduledGradingRun, run.id)
            record.sega_values = operation["computed"]
            sess.commit()
    return {key: outcome[key] for key in ("ok", "outcome", "save_attempted", "verification") if key in outcome} | {
        "date": outcome.get("date") or operation["sega_date"], "date_kept": bool(outcome.get("date_preserved"))}


def _work(job_id, run_id):
    from musai.automation.sega_writer import SaveRefused

    try:
        with browser_flags.gently():
            result = _result_for_run(job_id, run_id)
    except (ValueError, SaveRefused) as exc:
        result = {"ok": False, "error": str(exc)}
    except Exception as exc:
        LOG.warning("Scheduled grading run %s failed (%s)", run_id, type(exc).__name__)
        result = {"ok": False, "error": "Scheduled grading could not finish. Review the course before retrying."}
    with Session(engine) as sess:
        run = sess.get(ScheduledGradingRun, run_id)
        run.state = "done" if result.get("ok") else "needs_review"
        sess.commit()
    return result


def _settle_interrupted(sess) -> int:
    """A run whose job a restart cut off goes to `needs_review`, never back to `scheduled`.

    The job may have stopped after grading, or in the middle of a SEGA save; only the professor
    can tell which, so it is surfaced, not retried (task 09, December 13, 2026).
    """
    settled = 0
    for run in sess.exec(select(ScheduledGradingRun).where(ScheduledGradingRun.state == "running")).all():
        row = sess.get(JobRequest, run.job_id) if run.job_id else None
        job = jobs._shape(row) if row else None
        if job is None or jobs.interrupted(job):
            run.state = "needs_review"
            sess.add(run)
            if row is not None:
                row.status, row.finished_at = "failed", datetime.utcnow()
                result = json.loads(row.result_json or "{}")
                result.update(ok=False, interrupted=True,
                              error="MUS+AI restarted during this scheduled run. Review the course before retrying.")
                row.result_json = json.dumps(result, default=str)
                sess.add(row)
            settled += 1
    return settled


def settle():
    """Send runs that a restart cut off to review."""
    with Session(engine) as sess:
        if _settle_interrupted(sess):
            sess.commit()


def tick():
    from musai import scheduled_work

    settle()
    with Session(engine) as sess:
        since = scheduled_work.status(sess)["since"]
        if since is not None:
            # Came due while scheduled work was off: never run late, ask the professor instead.
            missed = sess.execute(update(ScheduledGradingRun).where(
                ScheduledGradingRun.state == "scheduled", ScheduledGradingRun.due_at < since,
            ).values(state="needs_review"))
            if missed.rowcount:
                sess.commit()
    with Session(engine) as sess:
        ready = list(sess.exec(select(ScheduledGradingRun.id).where(
            ScheduledGradingRun.state == "scheduled", ScheduledGradingRun.due_at <= datetime.utcnow()
        ).order_by(ScheduledGradingRun.due_at).limit(15)))
    for run_id in ready:
        _launch(run_id)


def _launch(run_id):
    from musai.web.routes_grader import _queue_lock

    with _queue_lock, Session(engine, expire_on_commit=False) as sess:
        record = sess.get(ScheduledGradingRun, run_id)
        if not record or record.state != "scheduled":
            return
        sess.execute(update(Course).where(Course.id == record.course_id).values(id=Course.id))
        sess.refresh(record)
        if record.state != "scheduled" or record.due_at > datetime.utcnow():
            return
        course = sess.get(Course, record.course_id)
        professor = sess.get(Professor, record.professor_id)
        if not course or not professor or course.professor_id != professor.id or not _enabled(sess, course).get("scheduled_grading"):
            record.state = "cancelled"
            sess.commit()
            return
        if any(jobs.running_for(professor.email, kind, target=course.id) for kind in (QUEUE_KIND, "course_dates")):
            return
        if jobs.course_busy(course.id):
            return  # still scheduled: the next look, a minute later, tries again
        existing = sess.exec(select(ScheduledGradingRun).where(
            ScheduledGradingRun.course_id == course.id, ScheduledGradingRun.state == "running")).all()
        for active in existing:
            job = jobs.get(active.job_id, owner=professor.email) if active.job_id else None
            if job and job["running"] and not job["stale"]:
                return
            active.state = "needs_review"
        params = {"target": course.id, "activities": [item[0] for item in record.scope["activities"]],
                  "live_grading": True, "scheduled": record.phase}
        job = JobRequest(kind=QUEUE_KIND, requested_by=professor.email, params_json=json.dumps(params))
        sess.add(job)
        sess.flush()
        record.job_id, record.state = job.id, "running"
        sess.commit()
    jobs.launch(job.id, QUEUE_KIND, owner=professor.email, params=params, work=lambda jid: _work(jid, run_id),
                writes=course.id)
