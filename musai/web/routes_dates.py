"""Review and apply Moodle activity dates for a professor's mapped grading periods."""

from datetime import date, timedelta
import hmac
import json
import logging

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import update
from sqlmodel import Session, select

from musai import audit, checklists, i18n, jobs, scheduled_work
from musai.config import settings
from musai.coursedates import editor, periods, scheduled_grading, store, tabmap, upcoming
from musai.db import engine
from musai.models import Activity, Course, JobRequest, Partial, Professor, ScheduledGradingRun
from musai.moodle_spaces import PORTAL, course_host
from musai.semesters import active_semester
from musai.web.app import templates
from musai.web.deps import current_professor, my_course, owned_course
from musai.web.language import current

router = APIRouter()

COURSE_DATES = "course_dates"
_log = logging.getLogger("uvicorn.error")
_PRIVATE = {"Cache-Control": "private, no-store"}

# Value encoding for the per-tab dropdown. A single string keeps the form trivial, and the
# labels are what a professor would say out loud.
SPECIAL_CHOICES = [
    (tabmap.KIND_ALWAYS_OPEN, "Always open"),
    (tabmap.KIND_MAKEUP, "Recovery (at the end)"),
    (tabmap.KIND_SKIP, "Leave unchanged"),
]


def _choices(count: int, language: str):
    out = []
    for i in range(1, count + 1):
        out.append((f"{i}:content", i18n.translate("Period {period} · content", language, period=i)))
        out.append((f"{i}:exam", i18n.translate("Period {period} · exam", language, period=i)))
    return out + [(value, i18n.translate(label, language)) for value, label in SPECIAL_CHOICES]


def _value(rule) -> str:
    if rule.kind == tabmap.KIND_PERIOD:
        return f"{rule.period}:{rule.slot}"
    return rule.kind


def _context(request: Request, course: Course, **extra) -> dict:
    with Session(engine, expire_on_commit=False) as sess:
        semester = (sess.get(Semester, course.semester_id) if course.semester_id else None) or active_semester(sess)
        try:
            data, cal, tmap, plan = store.compose(sess, course, semester)
            error = None
        except periods.PeriodError as exc:
            data = store.load(sess, course, semester)
            cal, tmap, plan, error = None, None, None, str(exc)
    return {
        "request": request, "course": course, "data": data, "calendar": cal,
        "tabmap": tmap, "plan": plan, "error": error,
        "choices": _choices(int(data["periods"]), current(request)), "value_of": _value,
        "semester": semester, **extra,
    }


@router.get("/courses/{course_id}/cronograma", response_class=HTMLResponse)
def page(request: Request, course_id: int, job_id: int | None = None, draft: int | None = None,
         read_job: int | None = None):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if draft:
            return _chat_draft(request, sess, professor, course, draft)
        job = _editor_job(professor, course, job_id) if job_id else None
        reading = _read_job(professor, course, read_job) if read_job else None
        return _render_editor(request, sess, professor, course, job=job, read_job=reading)


def _chat_draft(request, sess, professor, course, chat_job_id):
    """A date change proposed in the Course Assistant chat, opened in Preview (task 23 step 2).

    The chat's edits are applied again to the plan, which must still be the one they were planned
    on: replaying "a week later" on a plan that already holds it would move the dates twice. An
    applied proposal opens its Moodle run instead, and one whose plan changed since (saved here,
    or by another proposal) shows the current plan with a notice. From here the page's own review
    and confirmation decide; nothing is saved.
    """
    from musai.assistant.course_dates import STALE, fingerprint, plan_date_change
    from musai.web.routes_content import KIND as CHAT

    job = jobs.get(chat_job_id, owner=professor.email)
    dates = ((job or {}).get("result") or {}).get("dates") or {}
    edits = dates.get("edits")
    if not job or job["kind"] != CHAT or job["params"].get("target") != course.id or not isinstance(edits, dict):
        raise HTTPException(404, "No such date proposal.")
    if dates.get("applied"):
        return RedirectResponse(f"/courses/{course.id}/cronograma?job_id={int(dates['applied'])}", status_code=303)
    definitions, keys = editor.definitions(sess, course)
    current = editor.load(sess, course, definitions)
    if dates.get("base") != fingerprint(current):
        return _render_editor(request, sess, professor, course, error=STALE)
    try:
        draft = plan_date_change(current, edits, definitions, editor.dated_activities(sess, course, keys))
    except (ValueError, OverflowError) as exc:
        return _render_editor(request, sess, professor, course, error=_date_error(exc))
    return _render_editor(request, sess, professor, course, schedule=draft, action="preview")


def _date_csrf(professor_id, course_id):
    return hmac.digest(settings.session_secret.encode(), f"dates:{professor_id}:{course_id}".encode(), "sha256").hex()


_approval = editor.approval


def _editor_job(professor, course, job_id):
    job = jobs.get(job_id, owner=professor.email)
    if (not job or job["kind"] != COURSE_DATES or job["params"].get("target") != course.id
            or job["params"].get("action") != "schedule"):
        raise HTTPException(404, "No such dates run.")
    return job


#: Shared with the chat's date proposals (task 23 step 2).
_within_scheduled_work = editor.within_scheduled_work


def _plan_token(course, schedule) -> str:
    """The plan this page showed, signed, so the next post moves each activity's own dates with its
    period (`editor.carry`): the form holds only the period dates."""
    import base64

    body = base64.urlsafe_b64encode(schedule.model_dump_json().encode()).decode()
    return body + "." + hmac.digest(settings.session_secret.encode(), f"dates-base:{course.id}:{body}".encode(),
                                    "sha256").hex()


def _posted_plan(course, token):
    import base64

    if not isinstance(token, str) or "." not in token or len(token) > 400_000:
        return None
    body, signature = token.rsplit(".", 1)
    expected = hmac.digest(settings.session_secret.encode(), f"dates-base:{course.id}:{body}".encode(), "sha256").hex()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        return None
    try:
        return editor.Schedule.model_validate_json(base64.urlsafe_b64decode(body.encode()))
    except ValueError:
        return None


def _moodle_reading(sess, course) -> dict | None:
    """When Moodle's dates were last read for this course, for the page (`coursedates.current`)."""
    from musai.coursedates import current as moodle_dates
    from datetime import datetime

    data = moodle_dates.stored(sess, course)
    if not data:
        return None
    return {"at": scheduled_grading.local_time(datetime.fromisoformat(data["read_at"])),
            "fresh": moodle_dates.is_fresh(data),
            "errors": sum(1 for reading in data["activities"].values() if reading.get("error"))}


def _render_editor(request, sess, professor, course, *, schedule=None, action="", error="", job=None,
                   read_job=None):
    from musai.assistant.course_dates import covered, fingerprint, graded
    from musai.coursedates import current as moodle_dates

    definitions, keys = editor.definitions(sess, course)
    starting, source = editor.load_with_source(sess, course, definitions)
    starting = _within_scheduled_work(sess, starting)
    schedule = _within_scheduled_work(sess, schedule or starting)
    plan, late, has_inventory = editor.preview(sess, course, schedule, keys)
    planned = scheduled_grading.planned_runs(sess, course, schedule, keys, plan, late) if has_inventory else []
    recorded_runs = list(sess.exec(select(ScheduledGradingRun, Partial.name)
                         .join(Partial, Partial.id == ScheduledGradingRun.partial_id)
                         .where(ScheduledGradingRun.course_id == course.id,
                                ScheduledGradingRun.state != "cancelled")
                         .order_by(ScheduledGradingRun.due_at.desc()).limit(20)))
    groups = {item["key"]: [act for act in plan.activities if act.period == item["key"]]
              for item in definitions}
    named = {str(act.moodle_cmid): act.name for act in sess.exec(select(Activity).where(
        Activity.course_id == course.id)) if act.moodle_cmid}
    for item in definitions:
        window = schedule.windows[item["key"]]
        item["window"] = window
        item["suggested_exam"] = bool(schedule.exam_minutes and window.exam_closes == window.closes
                                      and window.exam_opens == max(window.opens, window.closes - timedelta(
                                          minutes=schedule.exam_minutes - (schedule.exam_minutes % 1440 == 0))))
        policy = window.late or schedule.late
        item["late_input_times"] = policy.dates(window.closes, schedule.ends) if policy.enabled and not item["special"] else (None, None)
    context = {
        "request": request, "course": course, "schedule": schedule, "definitions": definitions,
        "duration_fields": editor.duration_fields, "term_labels": editor.TERM_LABELS,
        "show_preview": action in {"preview", "review"}, "groups": groups, "targets": len(plan.writable),
        "late_count": len(late), "has_inventory": has_inventory, "error": error, "job": job,
        # A one-activity run (step 6C) names its activity; its stage is "activity".
        "scheduled_runs": [{"name": name, "stage": "activity" if scheduled_grading.activity_cmid(run.phase) else run.phase,
                            "activity": named.get(scheduled_grading.activity_cmid(run.phase) or "", ""),
                            "time": scheduled_grading.local_time(run.due_at),
                            "state": run.state, "job_id": run.job_id} for run, name in reversed(recorded_runs)],
        "csrf": _date_csrf(professor.id, course.id),
        "scheduled_work": scheduled_work.enabled(sess),
        # The periods scheduled grading covers, by label (task 23 step 6): all of them unless the chat chose some.
        "grading_periods": [item["label"] for item in definitions
                            if item["key"] in covered(schedule, definitions)],
        "grading_some": schedule.scheduled_grading and schedule.grading_periods is not None,
        # Single activities graded on their own (step 6C): name, and "close" or a local time.
        "graded_activities": [{"name": named.get(cmid, cmid), "at": at} for cmid, at in graded(schedule).items()],
        "approval": (_approval(sess, course, schedule, plan, late, planned)
                     if action == "review" and has_inventory and (plan.writable or planned or recorded_runs) else ""),
        # Where the plan started (December 19, 2026): "saved", "moodle" (Moodle's current dates, no saved
        # plan) or "suggested"; `draft` is True when what is shown differs from that starting plan.
        "plan_source": source, "draft": fingerprint(schedule) != fingerprint(starting),
        "own_dates": len(schedule.activities), "plan_base": _plan_token(course, schedule),
        "moodle_reading": _moodle_reading(sess, course), "readable": bool(moodle_dates.targets(sess, course)),
        "read_job": read_job,
    }
    template = "course_dates_editor.html" if request.headers.get("HX-Request") == "true" else "course_dates.html"
    return templates.TemplateResponse(request=request, name=template, context=context, headers=_PRIVATE)


@router.post("/courses/{course_id}/cronograma/editor", response_class=HTMLResponse)
async def edit_dates(request: Request, course_id: int):
    form = await request.form()
    action = form.get("action", "preview")
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        token = form.get("csrf", "")
        if not isinstance(token, str) or not hmac.compare_digest(token.encode(), _date_csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Dates and try again.")
        if action == "confirm":
            sess.execute(update(Course).where(Course.id == course.id).values(id=Course.id))
        definitions, keys = editor.definitions(sess, course)
        try:
            # The form holds the period dates; each activity's own dates move with its period from
            # the plan the page showed (or the starting plan, when that copy is missing).
            shown = _posted_plan(course, form.get("plan_base")) or editor.load(sess, course, definitions)
            schedule = _within_scheduled_work(sess, editor.carry(
                shown, editor.parse(form, definitions, recalculate=action == "calculate")))
            if editor.overtaken(schedule, editor.dated_activities(sess, course, keys)):
                raise editor.DateError(editor.OVERTAKEN)
            saved = editor.load(sess, course, definitions)
            if editor.late_already_open(sess, course, _within_scheduled_work(sess, saved), schedule, keys):
                raise editor.DateError(editor.LATE_OPEN)
        except (ValueError, OverflowError, TypeError) as exc:
            error = _date_error(exc)
            return _render_editor(request, sess, professor, course, error=error)
        if action != "confirm":
            return _render_editor(request, sess, professor, course, schedule=schedule, action=action)
        plan, late, has_inventory = editor.preview(sess, course, schedule, keys)
        planned = scheduled_grading.planned_runs(sess, course, schedule, keys, plan, late) if has_inventory else []
        expected = _approval(sess, course, schedule, plan, late, planned)
        approval = form.get("approval", "")
        if not has_inventory or not isinstance(approval, str) or not hmac.compare_digest(approval.encode(), expected.encode()):
            return _render_editor(request, sess, professor, course, schedule=schedule, action="review",
                                  error="Review the updated date plan before applying it.")
        running = jobs.running_for(professor.email, COURSE_DATES, target=course.id)
        if running:
            return _render_editor(request, sess, professor, course, schedule=schedule, action="preview",
                                  error="A date update is already running for this course.")
        if jobs.course_busy(course.id):
            return _render_editor(request, sess, professor, course, schedule=schedule, action="preview",
                                  error=jobs.COURSE_BUSY)
        job_id = _launch(sess, professor, course, schedule, plan, late, planned)
        if request.headers.get("HX-Request") == "true":
            response = _render_editor(request, sess, professor, course, schedule=schedule,
                                      job=_editor_job(professor, course, job_id))
            response.headers["HX-Replace-Url"] = f"/courses/{course_id}/cronograma?job_id={job_id}"
            return response
    return RedirectResponse(f"/courses/{course_id}/cronograma?job_id={job_id}", status_code=303)


_date_error = editor.error_message


def _launch(sess, professor, course, schedule, plan, late, planned):
    """Save the reviewed plan and start the Moodle job. The caller checked the approval and the lock."""
    params = {"target": course.id, "action": "schedule", "total": len(plan.writable)}
    run = JobRequest(kind=COURSE_DATES, requested_by=professor.email, params_json=json.dumps(params))
    sess.add(run)
    cancelled = dict(sess.exec(select(ScheduledGradingRun.id, ScheduledGradingRun.auto_sega).where(
        ScheduledGradingRun.course_id == course.id, ScheduledGradingRun.state == "scheduled")).all())
    scheduled_grading.cancel_pending(sess, course.id)
    previous = store.load(sess, course).get("date_editor")
    store.save_settings(sess, course.id, date_editor=schedule.model_dump(mode="json"))
    professor_id, course_id, owner, job_id = professor.id, course.id, professor.email, run.id
    scope = (str(course.moodle_course_id), course_host(course))
    jobs.launch(job_id, COURSE_DATES, owner=owner, params=params,
                work=lambda jid: _apply_editor(jid, professor_id, course_id, scope, plan, late, planned,
                                               previous_plan=previous, cancelled=cancelled), writes=course_id)
    return job_id


def apply_chat_draft(request, sess, professor, course, chat_job):
    """Confirm, from the chat card, the date change the chat proposed (task 23 step 2, turn B).

    The card was the review: its windows and counts came from the plan, the Moodle copy and the
    scheduled runs at proposal time, sealed in `dates.approval`. Here the same edits are applied
    again to the plan as it is now and sealed again; any difference (a plan saved since, a new
    Moodle read, a changed course) refuses and sends the professor to review. Then it is the
    page's own confirm: the same lock, the same running-job check, the same job.
    """
    from musai.assistant.course_dates import BUSY, CHANGED, GONE, fingerprint, plan_date_change

    dates = (chat_job.get("result") or {}).get("dates") or {}
    sealed = dates.get("approval")
    if not isinstance(dates.get("edits"), dict) or not isinstance(sealed, str) or dates.get("applied"):
        return None, GONE
    sess.execute(update(Course).where(Course.id == course.id).values(id=Course.id))
    definitions, keys = editor.definitions(sess, course)
    current = editor.load(sess, course, definitions)
    if dates.get("base") != fingerprint(current):
        return None, CHANGED
    try:
        schedule = _within_scheduled_work(sess, plan_date_change(current, dates["edits"], definitions,
                                                                 editor.dated_activities(sess, course, keys)))
    except (ValueError, OverflowError) as exc:
        return None, _date_error(exc)
    plan, late, has_inventory = editor.preview(sess, course, schedule, keys)
    planned = scheduled_grading.planned_runs(sess, course, schedule, keys, plan, late) if has_inventory else []
    if not has_inventory or not hmac.compare_digest(sealed.encode(),
                                                    _approval(sess, course, schedule, plan, late, planned).encode()):
        return None, CHANGED
    if jobs.running_for(professor.email, COURSE_DATES, target=course.id):
        return None, BUSY
    if jobs.course_busy(course.id):
        return None, jobs.COURSE_BUSY
    return _launch(sess, professor, course, schedule, plan, late, planned), ""


def assistant_dates(request, sess, professor, course, instruction):
    definitions, _ = editor.definitions(sess, course)
    try:
        current = editor.load(sess, course, definitions)
        draft = editor.carry(current, editor.assistant_update(current, instruction, definitions))
    except (ValueError, OverflowError) as exc:
        return _render_editor(request, sess, professor, course, error=_date_error(exc))
    return _render_editor(request, sess, professor, course, schedule=draft, action="preview")


@router.get("/courses/{course_id}/cronograma/jobs/{job_id}", response_class=HTMLResponse)
def date_progress(request: Request, course_id: int, job_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        return templates.TemplateResponse(request=request, name="course_dates_progress.html",
                                          context={"course": course, "job": _editor_job(professor, course, job_id)},
                                          headers=_PRIVATE)


# ── reading Moodle's current dates on demand (December 19, 2026) ─────────────

def _read_job(professor, course, job_id):
    job = jobs.get(job_id, owner=professor.email)
    if (not job or job["kind"] != COURSE_DATES or job["params"].get("target") != course.id
            or job["params"].get("action") != "read"):
        raise HTTPException(404, "No such dates reading.")
    return job


@router.post("/courses/{course_id}/cronograma/read", response_class=HTMLResponse)
def read_moodle(request: Request, course_id: int, csrf: str = Form("")):
    """Read every dated activity's current dates from its Moodle form. Read-only; one date job per course."""
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        if not hmac.compare_digest(csrf.encode(), _date_csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload Dates and try again.")
        from musai.coursedates import current as moodle_dates

        if not moodle_dates.targets(sess, course):
            return _render_editor(request, sess, professor, course,
                                  error="Read the course from Moodle on the Activities page first.")
        sess.execute(update(Course).where(Course.id == course.id).values(id=Course.id))
        if jobs.running_for(professor.email, COURSE_DATES, target=course.id):
            return _render_editor(request, sess, professor, course,
                                  error="A date update is already running for this course.")
        params = {"target": course.id, "action": "read"}
        run = JobRequest(kind=COURSE_DATES, requested_by=professor.email, params_json=json.dumps(params))
        sess.add(run)
        sess.commit()
        professor_id, job_id = professor.id, run.id
        scope = (str(course.moodle_course_id), course_host(course))
        jobs.launch(job_id, COURSE_DATES, owner=professor.email, params=params,
                    work=lambda jid: _read_dates(jid, professor_id, course_id, scope))
        if request.headers.get("HX-Request") == "true":
            response = _render_editor(request, sess, professor, course, read_job=_read_job(professor, course, job_id))
            response.headers["HX-Replace-Url"] = f"/courses/{course_id}/cronograma?read_job={job_id}"
            return response
    return RedirectResponse(f"/courses/{course_id}/cronograma?read_job={job_id}", status_code=303)


@router.get("/courses/{course_id}/cronograma/reads/{job_id}", response_class=HTMLResponse)
def read_progress(request: Request, course_id: int, job_id: int):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_testing=True)
        return templates.TemplateResponse(request=request, name="course_dates_read.html",
                                          context={"course": course, "read_job": _read_job(professor, course, job_id)},
                                          headers=_PRIVATE)


def _read_dates(job_id, professor_id, course_id, scope):
    from musai.coursedates import current as moodle_dates

    with Session(engine, expire_on_commit=False) as sess:
        course, professor = sess.get(Course, course_id), sess.get(Professor, professor_id)
        if (not course or not professor or course.professor_id != professor_id
                or (str(course.moodle_course_id), course_host(course)) != scope):
            return {"ok": False, "error": "The selected course changed."}
    error = moodle_dates.refresh(professor, course, on_step=lambda message: jobs.update(job_id, step=message))
    with Session(engine, expire_on_commit=False) as sess:
        reading = _moodle_reading(sess, course)
    return {"ok": not error, "error": error or None, "read_at": (reading or {}).get("at"),
            "errors": (reading or {}).get("errors", 0)}


def _apply_editor(job_id, professor_id, course_id, scope, plan, late, scheduled=(), *, previous_plan=False,
                  cancelled=()):
    """The Dates job. `previous_plan` is the saved plan before this one (None: none was saved) and
    `cancelled` the scheduled runs the launch cancelled. When the job ends without a verified write
    (every save failed, an early refusal, an exception), both are put back, so MUS+AI does not show
    dates Moodle never received (live, December 19, 2026: all 20 saves failed and the plan already
    said they had moved; Codex found the early exits the same day)."""
    finished = False
    try:
        result = _apply_editor_steps(job_id, professor_id, course_id, scope, plan, late, scheduled)
        # The rollback decision uses the activities outside the failures; the writer's own read-back
        # count (`verified`) goes to the receipt untouched (Codex, December 19).
        finished = result.get("_saved", 0) > 0 or (not plan.writable and bool(result.get("ok")))
        if finished:
            _record_schedule(job_id, professor_id, course_id, cancelled)
        return {key: value for key, value in result.items() if key != "_saved"}
    finally:
        if not finished and previous_plan is not False:
            _put_back(course_id, previous_plan, cancelled)


def _record_schedule(job_id, professor_id, course_id, before):
    """What this change put on the schedule, or took off it, for the History tab. Never fails the job."""
    try:
        with Session(engine) as sess:
            upcoming.record_changes(sess, course_id, job_id, dict(before), actor=sess.get(Professor, professor_id).email)
            sess.commit()
    except Exception as exc:                                     # noqa: BLE001
        _log.warning("The schedule change of job %s could not be recorded (%s)", job_id, type(exc).__name__)


def _put_back(course_id, previous_plan, cancelled):
    from datetime import datetime

    with Session(engine) as sess:
        store.save_settings(sess, course_id, date_editor=previous_plan)
        if cancelled:
            sess.execute(update(ScheduledGradingRun).where(
                ScheduledGradingRun.id.in_(list(cancelled)), ScheduledGradingRun.state == "cancelled",
                ScheduledGradingRun.due_at > datetime.utcnow()).values(state="scheduled"))
        sess.commit()


def _apply_editor_steps(job_id, professor_id, course_id, scope, plan, late, scheduled):
    from musai.automation.credentials import CredentialsMissing, resolve_for_professor
    from musai.coursedates import late_windows
    from musai.coursedates.apply import apply_plan

    with Session(engine, expire_on_commit=False) as sess:
        course, professor = sess.get(Course, course_id), sess.get(Professor, professor_id)
        if (not course or not professor or course.professor_id != professor_id
                or (str(course.moodle_course_id), course_host(course)) != scope):
            return {"ok": False, "error": "The selected course changed."}
        if plan.writable:
            try:
                identity = resolve_for_professor(professor, system="moodle")
            except CredentialsMissing:
                return {"ok": False, "error": "Save your Moodle login in Settings and try again."}
    def progress(count, total):
        jobs.update(job_id, result={"processed": count, "total": total, "last_activity": plan.writable[count - 1].name})

    def record(action, **detail):
        with Session(engine) as sess:
            audit.log(sess, action, actor=professor.email, env=course.moodle_env, dry_run=False,
                      target=f"course:{course_id} idc:{scope[0]}", detail={"job": job_id, "host": scope[1], **detail})
            sess.commit()

    if plan.writable:  # written before Moodle is touched: a run cut off halfway still leaves its trace
        record("course_dates_started", activities=[
            {"cmid": item.cmid, "changes": {change.field: change.when.isoformat() if change.when else None
                                            for change in item.changes}} for item in plan.writable])
    result = (apply_plan(idc=scope[0], plan=plan, dry_run=False, group_label=course.group_code,
                         expected_host=scope[1], exact_minutes=True, identity=identity,
                         direct_host="" if scope[1] == PORTAL else scope[1],
                         on_step=lambda message: jobs.update(job_id, step=message), on_activity=progress)
              if plan.writable else {"ok": True, "failures": []})
    failed = {str(item["cmid"]) for item in result.get("failures", ())}
    verified = {act.cmid for act in plan.writable} - failed
    if plan.writable:
        record("course_dates_written", ok=bool(result.get("ok")), written=sorted(verified), failed=sorted(failed))
    with Session(engine, expire_on_commit=False) as sess:
        from musai.coursedates import current as moodle_dates

        moodle_dates.record_written(sess, sess.get(Course, course_id), plan, {str(cmid) for cmid in verified})
        late_windows.arm(sess, course, job_id, late, verified)
        scheduled_grading.arm(sess, course, scheduled, verified)
        sess.commit()
    return {**{key: value for key, value in result.items() if key not in {"steps", "changes", "backup"}},
            "total": len(plan.writable), "processed": len(plan.writable), "_saved": len(verified)}


@router.post("/courses/{course_id}/cronograma/settings", response_class=HTMLResponse)
def save_settings(request: Request, course_id: int,
                  starts: str = Form(...), ends: str = Form(...),
                  periods_: int = Form(3, alias="periods"),
                  exam_days: int = Form(7), cutoff: str = Form("")):
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id, allow_testing=True)
        store.save_settings(sess, course_id, starts=starts, ends=ends,
                            periods=int(periods_), exam_days=int(exam_days),
                            cutoff=bool(cutoff))
    return templates.TemplateResponse(request, "course_dates_plan.html",
                                      _context(request, course, saved=True))


@router.post("/courses/{course_id}/cronograma/tab", response_class=HTMLResponse)
def save_tab(request: Request, course_id: int,
             section: int = Form(...), choice: str = Form(...)):
    """Record ONE tab's assignment as a manual decision.

    `manual: True` is the whole point — the map is re-guessed from the tab strip on every
    re-read, and without the flag a re-read would silently undo this.
    """
    kind, period, slot = tabmap.KIND_PERIOD, None, tabmap.SLOT_CONTENT
    if ":" in choice:
        p, slot = choice.split(":", 1)
        period = int(p)
    else:
        kind = choice

    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id, allow_testing=True)
        data = store.load(sess, course)
        saved = data.get("tabmap") or {"rules": []}
        rules = [r for r in saved.get("rules", []) if r["section"] != section]
        rules.append({"section": section, "kind": kind, "period": period, "slot": slot,
                      "manual": True})
        store.save_settings(sess, course_id, tabmap={"rules": rules})
    return templates.TemplateResponse(request, "course_dates_plan.html", _context(request, course))


@router.post("/courses/{course_id}/cronograma/shift", response_class=HTMLResponse)
def add_shift(request: Request, course_id: int,
              days: int = Form(...), period: str = Form("")):
    """Extend one parcial (or slide the whole calendar) by N days.

    This is the operation that actually repeats. The owner's own account of the manual version:
    *"some students will ask for an extension, so I would have to go back and extend the
    whole thing, every tab, every quiz, assignment…"*

    An empty `period` means the whole calendar. Adding a shift changes no dates in Moodle by
    itself — it re-cuts the plan, and the plan still has to be run.
    """
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id, allow_testing=True)
        data = store.load(sess, course)
        shifts = list(data.get("shifts") or [])
        shifts.append({"period": int(period) if period else None, "days": int(days)})
        store.save_settings(sess, course_id, shifts=shifts)
    return templates.TemplateResponse(request, "course_dates_plan.html", _context(request, course))


@router.post("/courses/{course_id}/cronograma/shift/drop", response_class=HTMLResponse)
def drop_shift(request: Request, course_id: int, index: int = Form(...)):
    """Remove one extension. Undo has to be as cheap as the action, or nobody experiments."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id, allow_testing=True)
        shifts = list(store.load(sess, course).get("shifts") or [])
        if 0 <= index < len(shifts):
            shifts.pop(index)
        store.save_settings(sess, course_id, shifts=shifts)
    return templates.TemplateResponse(request, "course_dates_plan.html", _context(request, course))


@router.post("/courses/{course_id}/cronograma/run", response_class=HTMLResponse)
def run(request: Request, course_id: int, confirm: str = Form("")):
    """Start the browser job after the professor confirms the date changes.

    Runs on `musai/jobs.py` like every other slow thing in the cockpit, which is what gives it
    the ownership check, the stale-vs-failed distinction and the shared waiting component. It
    used to have a job store of its own (`coursedates/jobs.py`, now removed) — three
    near-identical stores meant three places to add an owner to, and two of them were missed.
    """
    with Session(engine, expire_on_commit=False) as sess:
        prof, course = owned_course(request, sess, course_id, allow_testing=True)
        prof_id, email, cid, group = prof.id, prof.email, course.id, course.group_code

    if confirm != "apply":
        raise HTTPException(409, "Revisa y confirma el plan antes de aplicar las fechas.")

    already = jobs.running_for(email, COURSE_DATES, target=cid)
    if already:
        # Two browser sessions writing dates to one course, as the same Moodle user, is the
        # shape of the bug that double-sent 35 students a message.
        return _work(request, already["id"], email)

    job_id = jobs.start(
        COURSE_DATES, owner=email,
        params={"target": cid, "group": group, "action": "apply"},
        work=lambda jid: _dates_work(jid, prof_id, cid), writes=cid,
    )
    return _work(request, job_id, email)


def _work(request: Request, job_id: int, owner: str):
    from musai.web.routes_transfer import _work_context

    job = jobs.get(job_id, owner=owner)
    return templates.TemplateResponse(
        request, "work_progress.html", _work_context(request, job, job_id=job_id, kind=COURSE_DATES))


def _dates_work(job_id: int, professor_id: int, course_id: int) -> dict:
    """Cut the plan from the SAVED snapshot and write it, activity by activity.

    🔴 Reads the plan fresh here rather than taking it from the request. The professor may have
    adjusted a tab or added a shift between loading the page and pressing the button, and a plan
    carried through the form would be a **cache of a decision she has already changed** — which
    on this surface means writing last-minute-corrected dates as the uncorrected ones.
    """
    from musai.automation.credentials import CredentialsMissing, resolve_for_professor
    from musai.coursedates.apply import apply_plan
    from musai.models import Professor

    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine, expire_on_commit=False) as sess:
        prof = sess.get(Professor, professor_id)
        course = sess.get(Course, course_id)
        idc, group, host = course.moodle_course_id, course.group_code, course_host(course)
        if not idc:
            return {"ok": False, "refused": True,
                    "error": f"{group} no tiene id de curso en Moodle."}
        try:
            _data, _cal, _tmap, plan = store.compose(sess, course)
        except periods.PeriodError as exc:
            return {"ok": False, "refused": True, "error": str(exc)}

    if plan is None:
        return {"ok": False, "refused": True,
                "error": "Primero hay que leer el curso — MUS+AI no sabe qué actividades tiene."}

    # 🔴 The signed-in professor's OWN account, from the vault, with no fallback.
    #
    # Until 2026-08-14 this path called `apply_plan` with no identity at all, which resolves to
    # `UACH_USERNAME`/`UACH_PASSWORD` in `.env` — the owner's account. On his own machine, with one
    # user, that was invisibly correct. The moment a colleague signs in and presses *Aplicar* on
    # her own course, it becomes a browser logging in as the owner to write dates into a course he
    # does not teach: it either fails with a permissions error she cannot interpret, or it
    # succeeds and Moodle records HIM as the author of every date in her gradebook.
    #
    # Note `identity=` and not `as_user=`: the username road looks up MOODLE_PWD_<USER> in .env
    # and would refuse a professor whose password is in the vault.
    try:
        identity = resolve_for_professor(prof, system="moodle")
    except CredentialsMissing as e:
        return {"ok": False, "refused": True, "error": str(e)}

    step(f"Abriendo {group} (idc {idc}) como {identity.username}…")
    result = apply_plan(idc=idc, plan=plan, dry_run=False, headless=True,
                        group_label=group, identity=identity, on_step=step,
                        direct_host="" if host == PORTAL else host)
    result = {k: v for k, v in result.items() if k != "steps"}
    result["action"] = "apply"
    return result
