"""Course overview, workflow navigation, activity mapping, grading, and evidence export.

The shared workspace overviews read MUSAI's own record of a course.

🔴 Every route resolves its course through `deps.my_course`. See `musai/web/deps.py` — the
2026-08-14 audit found this module's `POST /{id}/mapping` rewriting any course's activity→
partial mapping with no ownership check at all.
"""

import hmac
import re
from datetime import datetime
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlmodel import Session, select

from musai import activitymap, activitysync, checklists, i18n, jobs
from musai.automation.credentials import CredentialsMissing
from musai.coursedates import store as dates_store
from musai.coursedates.scheduled_grading import local_time
from musai.db import engine
from musai.grading import gradebook_sheet, methods, passing, queue, sega_preview, weights
from musai.grading.matrix import build_grade_matrix
from musai.mapping import sega_group_of
from musai.models import (Activity, Course, CourseFaculty,
                          Enrollment, Grade, GradebookItem, Partial, PartialGrade, Professor, Semester, Student)
from musai.moodle_spaces import PORTAL, course_host, dates_and_gradebook
from musai.reporting.export import workbook_bytes
from musai.sega_periods import PERIODS, SPECIAL_PERIODS, evaluation_label, is_special_period
from musai.semesters import campus_time
from musai.special_exams import course_board_url
from musai.web import activity_views
from musai.web.app import templates
from musai.web.deps import my_course, owned_course
from musai.web.format import day_month
from musai.web.language import current

router = APIRouter(prefix="/courses")

#: This job kind lives here rather than in `musai/jobs.py` because it belongs to this tab.
#: `jobs.py` names the kinds that several routers share; a one-router kind naming itself keeps
#: that list meaningful.
ACTIVITY_IMPORT = "activity_import"
GRADEBOOK_IMPORT = "gradebook_import"
_activity_import_lock = Lock()


def _work_fragment(request: Request, job_id: int, owner: str, *,
                   kind: str = ACTIVITY_IMPORT):
    """Render the shared waiting component for a job started here.

    ⚠️ `kind` used to be hardcoded to `ACTIVITY_IMPORT`, which was fine while this router ran one
    job. It is a parameter now because the wrong kind picks the wrong checklist — every item would
    sit grey for the whole run with nothing on screen saying why, which is the exact silent
    failure `test_every_matcher_appears_in_the_code_that_emits_it` exists to prevent.
    """
    from musai.web.routes_transfer import _render_work

    job = jobs.get(job_id, owner=owner)
    return _render_work(request, job, job_id=job_id, kind=kind)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

def _course_state(sess: Session, course: Course) -> dict:
    """What MUSAI knows about this course — the numbers every tab's badge is derived from.

    One function so the Overview's summary and the tab strip's dots cannot disagree. A dot on
    "Activities" that says work is pending, next to an Overview that says everything is mapped,
    is worse than no dot: it teaches the professor to ignore both.
    """
    activities = list(sess.exec(
        select(Activity).where(Activity.course_id == course.id).order_by(Activity.name)).all())
    partials = list(sess.exec(
        select(Partial).where(Partial.course_id == course.id).order_by(Partial.id)).all())
    students = len(sess.exec(
        select(Enrollment).where(Enrollment.course_id == course.id)).all())
    unmapped = [a for a in activities if a.partial_id is None]
    partial_ids = [p.id for p in partials]
    graded = len(sess.exec(
        select(PartialGrade).where(PartialGrade.partial_id.in_(partial_ids))).all()
    ) if partial_ids else 0

    return {
        "activities": activities,
        "partials": partials,
        "students": students,
        "unmapped": unmapped,
        "n_activities": len(activities),
        "n_unmapped": len(unmapped),
        "n_partials": len(partials),
        "n_graded": graded,
    }


def _tab_badges(state: dict) -> dict:
    """Which tabs have something waiting. A dot is a claim, so each one names its evidence."""
    badges = {}
    if state["n_unmapped"]:
        badges["activities"] = (f"{state['n_unmapped']} activity"
                                f"{'' if state['n_unmapped'] == 1 else 's'} not assigned "
                                f"to a partial")
    return badges


def next_step(course: Course, state: dict, language: str = "en") -> dict | None:
    """The **one** thing to do next on this course, or `None` when nothing is missing.

    Python rather than a Jinja conditional, for two reasons that are the same reason: it is a
    decision, not a presentation detail, and a decision the professor will act on ought to be
    testable without rendering HTML. The Jinja draft of this was a five-branch inline `if`
    expression spanning twenty lines — unreadable, and unreachable from a test.

    Ordered by dependency, not by severity: each step is worthless until the one above it is
    done, so showing the second while the first is unmet just sends someone to a page that
    cannot work yet.
    """
    if not course.moodle_course_id:
        return {
            "title": i18n.translate("This course has no Moodle id yet", language),
            "body": i18n.translate("Refresh your course list from the cockpit to connect this course to Moodle.", language),
            "label": i18n.translate("Back to the cockpit", language), "href": "/",
        }
    if not state["n_activities"]:
        return {
            "title": i18n.translate("MUS+AI does not know this course's activities yet", language),
            "body": i18n.translate("Import the Moodle activities to set grading periods, calculate grades, and plan dates.", language),
            "label": i18n.translate("Go to Activities", language), "href": f"/courses/{course.id}/activities",
        }
    if not state["n_partials"]:
        return {
            "title": i18n.translate("This course has no partials", language),
            "body": i18n.translate("Add a grading period so you can assign activities and calculate grades.", language),
            "label": i18n.translate("See Grades", language), "href": f"/courses/{course.id}/grades",
        }
    n = state["n_unmapped"]
    if n:
        return {
            "title": i18n.translate("1 activity is not assigned to a partial", language) if n == 1 else
                     i18n.translate("{count} activities are not assigned to a partial", language, count=n),
            "body": i18n.translate("Only activities assigned to a grading period count toward grades.", language),
            "label": i18n.translate("Assign them", language), "href": f"/courses/{course.id}/activities",
        }
    return None


# ── Overview ──────────────────────────────────────────────────────────────────
@router.get("/{course_id}/overview", response_class=HTMLResponse)
def course_overview(request: Request, course_id: int):
    """The course at a glance: what MUSAI holds, and what is missing before it can help."""
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id, allow_catalog=True)
        state = _course_state(sess, course)
        semester = sess.get(Semester, course.semester_id)
        faculty = sess.get(CourseFaculty, course_id)
        graduate = passing.is_graduate(sess, course)

    return templates.TemplateResponse(request, "course_overview.html", {
        "request": request,
        "course": course,
        "semester": semester,
        "faculty_name": faculty.name if faculty else "",
        "graduate": graduate, "pass_mark": passing.GRADUATE if graduate else passing.UNDERGRADUATE,
        "sega_group": sega_group_of(course), "group_error": request.query_params.get("group_error") == "1",
        "tab_badges": _tab_badges(state),
        "next_step": next_step(course, state, current(request)),
        **state,
        **_gradebook_freshness(course, state.get('students', 0), current(request)),
    })


@router.get("/{course_id}/workspace/{area}", response_class=HTMLResponse)
def course_workspace(request: Request, course_id: int, area: str, proposal: int | None = None,
                     plan: int | None = None):
    """Open a course workflow or its read-only overview until the host supports it."""
    from musai.coursebuild import content_history
    from musai.web import routes_content, routes_recovery, routes_syllabus

    existing_routes = {"dates": "cronograma", "grading": "grades", "management": "transfer"}
    content = {}
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if area != "content" and area not in existing_routes:
            raise HTTPException(404, "No such course workflow.")
        # In the owner's Capacitación testing, Dates opens the Dates page; Grades keeps its workspace
        # (the recovery simulation lives there) with a link to the Gradebook below.
        opens = not course.catalog_only or (area == "dates" and dates_and_gradebook(professor, course))
        if opens and area in existing_routes:
            return RedirectResponse(f"/courses/{course_id}/{existing_routes[area]}", status_code=303)
        if area == "content":
            content = routes_content.context(sess, professor, course)
            if plan is not None:
                content.update(routes_syllabus.context(professor, course, plan))
            elif content["content_moodle_ready"]:
                content["content_job"] = routes_content.page_job(professor.email, course_id, proposal)
            else:
                snapshot = dates_store.snapshot(sess, course_id)
                content["sections"] = snapshot["sections"] if snapshot else []
            active = content.get("plan_job") or content.get("content_job")
            content["thread"] = [] if active and active["params"].get("new_conversation") else content_history.thread(
                professor.email, course_id, before_id=active["id"] if active else None)
            content["recent_requests"] = content_history.recent(
                sess, owner=professor.email, course_id=course_id,
                current_id=active["id"] if active else 0,
                include_content=content["content_moodle_ready"],
            )
            # "Earlier messages": the cursor below what is on screen (None: nothing older, or no
            # Assistant here), and whether each shown turn's picture and files are still stored.
            shown = [turn["id"] for turn in content["thread"]] + ([active["id"]] if active else [])
            content["history_before"] = content_history.history_before(
                sess, owner=professor.email, course_id=course_id, shown=shown,
            ) if content["content_moodle_ready"] else None
            content_history.mark_attachments(professor.id, content["thread"] + ([active] if active else []))
        elif area == "grading":
            if routes_recovery.simulation_available(professor, course):
                content["recovery_simulation_url"] = f"/courses/{course_id}/recovery/simulation"
            if dates_and_gradebook(professor, course):
                content["gradebook_url"] = f"/courses/{course_id}/grades"
        elif area == "management" and routes_content.enabled(professor, course):
            content["activity_backups"] = routes_content.recent_activity_backups(professor, course)
    syllabus_error = getattr(request.state, "syllabus_error", None)
    if (area == "content" and request.headers.get("x-musai-fragment") == "turn" and not syllabus_error
            and (content.get("plan_job") or content.get("content_job"))):
        # The Course Assistant chat posted with fetch and followed the redirect here: answer with
        # the new turn's card alone, so the page updates in place instead of reloading.
        return templates.TemplateResponse(request, "content_turn.html", {
            "request": request, "course": course, "area": area, **content,
        }, headers={"Cache-Control": "private, no-store", "X-MUSAI-Turn": "1"})
    return templates.TemplateResponse(request, "course_workspace.html", {
        "request": request,
        "course": course,
        "area": area,
        "syllabus_error": syllabus_error,
        "syllabus_text": getattr(request.state, "syllabus_text", None),
        **content,
    }, status_code=400 if syllabus_error else 200,
       headers={"Cache-Control": "private, no-store"} if area == "content" else None)


@router.get("/{course_id}", response_class=HTMLResponse)
def course_home(request: Request, course_id: int):
    return course_workspace(request, course_id, area="content")


@router.post("/{course_id}/faculty", response_class=RedirectResponse)
def save_course_faculty(request: Request, course_id: int, faculty: str = Form("", max_length=150)):
    name = " ".join(faculty.split())
    with Session(engine) as sess:
        my_course(request, sess, course_id, allow_catalog=True)
        record = sess.get(CourseFaculty, course_id)
        if name:
            if record is None:
                record = CourseFaculty(course_id=course_id, name=name)
            record.name = name
            sess.add(record)
        elif record:
            sess.delete(record)
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/overview", status_code=303)


@router.post("/{course_id}/program", response_class=RedirectResponse)
def save_course_program(request: Request, course_id: int, program: str = Form("", max_length=20)):
    """Undergraduate or graduate, for a course whose name doesn't say it: what the course is passed with."""
    from musai.assistant import course_passing

    with Session(engine) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if program not in {"undergraduate", "graduate"}:
            raise HTTPException(422, "Choose undergraduate or graduate.")
        course_passing.save(sess, professor, course, program == "graduate", via="overview")
        sess.commit()
    return RedirectResponse(f"/courses/{course_id}/overview", status_code=303)


@router.post("/{course_id}/group", response_class=RedirectResponse)
def save_course_group(request: Request, course_id: int, group: str = Form("", max_length=60),
                      subject: str = Form("", max_length=200)):
    """The group and subject as SEGA lists them, for a course whose Moodle name doesn't say."""
    from musai.mapping import _level_from, normalize_group_code, sega_group_code

    group, subject = " ".join(group.split()).upper(), " ".join(subject.split()).upper()
    page = f"/courses/{course_id}/overview"
    with Session(engine) as sess:
        course = my_course(request, sess, course_id)
        if not re.fullmatch(r"[0-9A-ZÑ][0-9A-ZÑ ./-]{1,29}", group) or not 2 <= len(subject) <= 120:
            return RedirectResponse(f"{page}?group_error=1#sega-group", status_code=303)
        course.moodle_fullname = course.moodle_fullname or course.subject
        course.group_code, course.sega_group_label = normalize_group_code(group), sega_group_code(group)
        course.subject, course.level = subject, _level_from(subject, group)
        sess.add(course)
        sess.commit()
    return RedirectResponse(page, status_code=303)


# ── Activities & mapping ──────────────────────────────────────────────────────
@router.post("/{course_id}/activity-view/{tab}")
async def save_activity_view(request: Request, course_id: int, tab: str,
                             csrf: str = Form(""), intent: Literal["apply", "clear"] = Form("apply")):
    form = await request.form()
    with Session(engine) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=tab == "activities")
        if tab not in {"activities", "grader"}:
            raise HTTPException(404, "No such activity view.")
        if not hmac.compare_digest(csrf.encode(), activity_views.csrf(professor.id, course.id, tab).encode()):
            raise HTTPException(403, "Reload the activity list and try again.")
        filters = activity_views.values(form if intent == "apply" else {}, tab=tab)
        activity_views.save(sess, professor.id, course.id, tab, filters)
    return RedirectResponse(f"/courses/{course_id}/{tab}", status_code=303)


@router.get("/{course_id}/activities", response_class=HTMLResponse)
def activities_page(request: Request, course_id: int, saved: str = ""):
    """Each activity's partial and category — the input the whole grade engine runs on."""
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        state = _course_state(sess, course)
        snap = dates_store.snapshot(sess, course.id)
        read_at = dates_store.snapshot_read_at(sess, course.id) if snap else None
        overrides, detected = methods.activity_settings(sess, course.id, snap)
        unassigned_ids = activitymap.unassigned_ids(sess, course.id)
        setup = weights.settings_for(sess, course_id)
        legacy_periods = activitymap.legacy_periods(sess, course_id)
        legacy = {act.category for act in state["activities"] if act.partial_id and act.category in weights.BUILTIN}
        if legacy_periods:
            legacy.update(weights.BUILTIN)
        categories = [weights.DEFAULT, weights.UNASSIGNED, *(key for key in weights.BUILTIN if key in legacy),
                      *setup.categories]
        local_ids = [act.id for act in state["activities"] if act.moodle_modname == weights.LOCAL]
        gradebook_items = {item.activity_id: item for item in sess.exec(select(GradebookItem).where(
            GradebookItem.activity_id.in_(local_ids)))} if local_ids else {}
        records = queue.activity_rows(state["activities"], state["partials"], overrides, detected,
                                      unassigned_ids, setup.categories)
        filters = activity_views.load(sess, professor.id, course.id, "activities", request.query_params)
        visible = queue.filtered(records, filters)
        grading = {row["activity"].id: row["settings"] for row in visible}
        proposals = [proposal for proposal in activitymap.propose(sess, course, snap, language=current(request))
                     if proposal.activity_id in grading and not grading[proposal.activity_id]["period"]]
        by_activity = {p.activity_id: p for p in proposals}
        period_ids = {evaluation_label(p.sega_evaluacion): p.id for p in reversed(state["partials"])}

    return templates.TemplateResponse(request, "course_activities.html", {
        "request": request,
        "course": course,
        "categories": categories,
        "custom_categories": setup.categories,
        "grading": grading,
        "grading_methods": methods.LABELS,
        "unassigned_ids": unassigned_ids,
        "saved": bool(saved),
        "saved_activity": saved == "activity",
        "gradebook_csrf": activity_views.csrf(professor.id, course.id, "gradebook"),
        "gradebook_items": gradebook_items,
        "proposals": by_activity,
        "suggested_categories": {p.activity_id: activitymap.suggested_category(p, legacy_periods) for p in proposals},
        "proposal_summary": activitymap.summarise(proposals),
        "has_snapshot": bool(snap),
        # Campus time of the last whole-course Moodle read ("2026-12-18 14:05"), "" when unknown.
        "snapshot_read_label": local_time(read_at) if read_at else "",
        "identity_conflicts": snap.get("identity_conflicts", []) if snap else [],
        "tab_badges": _tab_badges(state),
        **state,
        **activity_views.context(professor, course, "activities", records, filters),
        "activities": [row["activity"] for row in visible],
        "filtered": queue.has_filters(filters),
        "inventory_url": activity_views.url(course_id, "activities", filters),
        "refresh_url": activity_views.url(course_id, "activities/import", filters),
        "mapping_url": activity_views.url(course_id, "mapping", filters),
        "ordinary_partials": [p for p in state["partials"] if not is_special_period(p.sega_evaluacion)],
        "special_options": {period: period_ids.get(period) for period in SPECIAL_PERIODS},
    }, headers={"Cache-Control": "private, no-store"})


@router.post("/{course_id}/activities/import", response_class=HTMLResponse)
def import_activities(request: Request, course_id: int, retry_job_id: int | None = Form(None),
                      visible_ids: str | None = Form(None, max_length=20000)):
    """Refresh the displayed activities, or import the course when the view is unfiltered.

    The same browser trip the Cronograma needs, so it saves the structure snapshot too — one
    read serves both tabs. A course has one page load per tab, so doing this twice is a minute
    of a professor's morning spent learning the same thing twice.
    """
    with Session(engine, expire_on_commit=False) as sess:
        prof, course = owned_course(request, sess, course_id, allow_catalog=True)
        prof_id, email, cid, group = prof.id, prof.email, course.id, course.group_code
        sync = activitysync.receipt(course, None)
        if retry_job_id is not None:
            parent = jobs.get(retry_job_id, owner=email)
            pending = parent["result"].get("activity_sync") if parent else None
            if (not pending or pending["job_id"] != retry_job_id or pending["status"] != "pending"
                    or not activitysync.matches(course, pending) or (parent["running"] and not parent["stale"])):
                raise HTTPException(404, "No pending activity sync for this course.")
            sync = pending
        elif queue.has_filters(filters := activity_views.values(request.query_params)):
            shown = set(visible_ids.split(",")) if visible_ids is not None else None
            selected = [row["activity"].id for row in queue.filtered(queue.rows(sess, cid), filters)
                        if shown is None or str(row["activity"].id) in shown]
            if not selected:
                raise HTTPException(409, "No activities match this view.")
            sync["activity_ids"] = sorted(selected)

    with _activity_import_lock:
        already = jobs.running_for(email, ACTIVITY_IMPORT, target=cid)
        if already:
            if (already["params"].get("retry_job_id"), already["params"].get("activity_ids")) == (
                    retry_job_id, sync.get("activity_ids")):
                return _work_fragment(request, already["id"], email)
            raise HTTPException(409, "An activity refresh is already running for this course.")
        job_id = jobs.start(
            ACTIVITY_IMPORT, owner=email, params={"target": cid, "group": group, "retry_job_id": retry_job_id,
                                                 "activity_ids": sync.get("activity_ids")},
            work=lambda jid: _import_work(jid, prof_id, sync),
        )
    return _work_fragment(request, job_id, email)


def _import_work(job_id: int, professor_id: int, sync: dict) -> dict:
    from sqlalchemy.exc import SQLAlchemyError

    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine, expire_on_commit=False) as sess:
        prof = sess.get(Professor, professor_id)
    parent_id = sync["job_id"]
    retry = {"activity_sync": sync} if parent_id else {}
    try:
        if prof is None:
            raise activitysync.SyncError("The selected course is unavailable.")
        result = activitysync.import_result(engine, prof, {**sync, "job_id": parent_id or job_id}, on_step=step)
    except (CredentialsMissing, activitysync.SyncError) as exc:
        reason = exc.code if isinstance(exc, activitysync.SyncError) else "credentials_missing"
        return {"ok": False, "error": str(exc), "diagnostics_error_code": reason,
                "refused": not bool(parent_id), **retry}
    except SQLAlchemyError:
        return {"ok": False, "error": "MUS+AI could not save the activity inventory. Try the sync again.", **retry}

    if sync.get("activity_ids") is not None:
        step(f"{result['matched']} of {len(sync['activity_ids'])} selected activities matched in Moodle.")
    else:
        step(f"{result['created']} new · {result['matched']} already known · "
             f"{result['found']} gradable of {sum(result['skipped'].values()) + result['found']} "
             f"things in the course")
    if result["vanished"]:
        # Reported, never acted on — an Activity row owns its grades.
        step(f"⚠ {len(result['vanished'])} activity(ies) MUS+AI knows are no longer in the "
             f"course; they were kept.")
    if parent_id:
        jobs.update(parent_id, result={"activity_sync": result})
    return {"ok": True, **result, "activity_sync": result}


@router.post("/{course_id}/mapping", response_class=RedirectResponse)
async def save_mapping(request: Request, course_id: int):
    """Save activity → partial + category assignments (submitted as a flat form)."""
    form = await request.form()
    with Session(engine, expire_on_commit=False) as sess:
        # 🔴 The ownership check comes FIRST, before the form is applied. Until 2026-08-14
        # this route took a course id off the URL and rewrote that course's activity→partial
        # mapping with no check at all — a blind write into a colleague's gradebook shape,
        # reachable by changing one digit.
        my_course(request, sess, course_id, allow_catalog=True)
        from musai.grading import mapping_changes

        partials = list(sess.exec(select(Partial).where(Partial.course_id == course_id).order_by(Partial.id)))
        activities = sess.exec(
            select(Activity).where(Activity.course_id == course_id)
        ).all()
        filters = activity_views.values(request.query_params)
        if queue.has_filters(filters):
            setup = weights.settings_for(sess, course_id)
            overrides, detected = methods.activity_settings(sess, course_id, dates_store.snapshot(sess, course_id))
            records = queue.activity_rows(activities, partials, overrides, detected,
                                          activitymap.unassigned_ids(sess, course_id), setup.categories)
            activities = [row["activity"] for row in queue.filtered(records, filters)]
        wanted = []
        for act in activities:
            method = form.get(f"grader_{act.id}")
            if method is not None:
                try:
                    methods.set_override(sess, act.id, method)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
            choice = form.get(f"partial_{act.id}")
            if choice is not None:
                wanted.append((act, choice, form.get(f"category_{act.id}")))
        try:
            mapping_changes.apply(sess, course_id, wanted)
        except mapping_changes.MappingError as exc:
            raise HTTPException(422, str(exc)) from None
        sess.commit()
    url = f"/courses/{course_id}/activities?saved=1"
    if any(key in request.query_params for key in queue.FILTERS):
        url = activity_views.url(course_id, "activities", activity_views.values(request.query_params), saved=1)
    return RedirectResponse(url, status_code=303)


# ── Gradebook refresh ─────────────────────────────────────────────────────────
@router.post("/{course_id}/gradebook/refresh", response_class=HTMLResponse)
def refresh_gradebook(request: Request, course_id: int):
    """Download this course's Moodle gradebook and read it into MUSAI.

    🔴 **This is the only way enrolment gets into MUSAI, and until now it was CLI-only.**
    `Enrollment` rows are created in exactly one place — `grading/ingest.py`, from a gradebook
    export — and the participants page has never been read into the database at all. So the
    Overview tile reading *"Students · 10"* was never a roster; it was the size of the last file
    ingested. The owner hit this on 1-LED-A: 10 in MUSAI, 30-something in the live course, and no
    button anywhere in the cockpit to fix it. `musai/automation/messaging.py:211` had already
    written up that exact course as the worked example of the hazard.

    Read-only against Moodle: one login, one course open, one export download. It writes only
    MUSAI's own database, which is why there is no dry-run branch and no confirmation.
    """
    with Session(engine, expire_on_commit=False) as sess:
        prof, course = owned_course(request, sess, course_id, allow_testing=True)
        prof_id, email, cid, group = prof.id, prof.email, course.id, course.group_code

    already = jobs.running_for(email, GRADEBOOK_IMPORT, target=cid)
    if already:
        # Not an error. Two concurrent Playwright sessions on one Moodle account is the bug that
        # double-sent 35 students, so a second press shows the run that is already going.
        return _work_fragment(request, already["id"], email, kind=GRADEBOOK_IMPORT)

    job_id = jobs.start(
        GRADEBOOK_IMPORT, owner=email, params={"target": cid, "group": group},
        work=lambda jid: _gradebook_work(jid, prof_id, cid),
    )
    return _work_fragment(request, job_id, email, kind=GRADEBOOK_IMPORT)


def _gradebook_work(job_id: int, professor_id: int, course_id: int,
                    activity_ids: list[int] | None = None, *, student_targets: dict[int, set[str]] | None = None,
                    instructor_notes: dict[tuple[int, str], str] | None = None) -> dict:
    from musai.automation.credentials import CredentialsMissing, resolve_for_professor
    from musai.automation.moodle_export import export_gradebook_ods
    from musai.grading.ingest import ingest_gradebook

    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        prof = sess.get(Professor, professor_id)
        if not course or not prof or course.professor_id != professor_id:
            return {"ok": False, "refused": True, "error": "The course is no longer available to this professor."}
        idc, group, subject = course.moodle_course_id, course.group_code, course.subject
        host = course_host(course)
        before = len(course.enrollments)

    if not idc:
        return {"ok": False, "refused": True,
                "error": f"{group} has no Moodle course id yet. Re-map your courses from the "
                         f"cockpit first — nothing here can read a course MUS+AI cannot find."}
    try:
        identity = resolve_for_professor(prof, system="moodle")
    except CredentialsMissing as e:
        # 🔴 A refusal, not a crash, and never a fallback to another account.
        return {"ok": False, "refused": True, "error": str(e)}

    # 🔴 `identity=`, never `as_user=identity.username` — same reasoning as `_import_work` above.
    # Until 2026-08-14 `export_gradebook_ods` read `settings.uach_*` directly and had neither
    # parameter, so this button would have downloaded every professor's gradebook as the owner.
    ods = export_gradebook_ods(idc, materia=subject, grupo=group, headless=True,
                               identity=identity, on_step=step, expected_host="" if host == PORTAL else host)

    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        if not course or course.professor_id != professor_id or (course.moodle_course_id, course_host(course)) != (idc, host):
            return {"ok": False, "refused": True, "error": "The Moodle course mapping changed during the download."}
        counts = ingest_gradebook(sess, course, ods, activity_ids=set(activity_ids) if activity_ids is not None else None,
                                  student_targets=student_targets, instructor_notes=instructor_notes)
        sess.commit()
        after = len(course.enrollments)
        stamped = course.gradebook_ingested_at

    # ⚠️ Reports the ENROLMENT DELTA, not just the file's row count. "10 → 33 students" is the
    # sentence a professor came here for; "23 new enrollments" makes them do the arithmetic, and
    # a bare "done" tells them nothing about whether the thing they noticed is fixed.
    if activity_ids is not None:
        step(f"{len(counts['matched_activity_ids'])} selected activities found · "
             f"{counts['grades_new']} new / {counts['grades_updated']} updated grades.")
    elif after == before and not (counts["grades_new"] or counts["grades_updated"] or counts["grades_removed"]):
        step(f"No change — still {after} students, same grades.")
    else:
        roster_change = ""
        if counts.get("enrollments_removed"):
            roster_change = f" · {counts['enrollments_removed']} no longer enrolled"
        step(f"{before} → {after} students{roster_change} · {counts['grades_new']} new / "
             f"{counts['grades_updated']} updated grades"
             + (f" · {counts['grades_removed']} removed, as in Moodle" if counts["grades_removed"] else ""))
    return {"ok": True, "students_before": before, "students_after": after,
            "ingested_at": stamped, "file": str(ods), **counts}


#: A gradebook older than this is called out on screen. Chosen as "older than a fortnight", the
#: scale on which a cohort actually changes: enrolments move in the first weeks of a semester, and
#: a count taken before that is the one that misleads.
GRADEBOOK_STALE_DAYS = 14


def _gradebook_freshness(course: Course, students: int = 0, lang: str = "en") -> dict:
    """How old this course's student count is, in the words the page prints.

    🔴 **THREE states, not two.** The first version had two and printed a falsehood: every course
    that existed before this column was added has enrolments but a NULL timestamp (the migration
    deliberately does not backfill a date it cannot know), so 1-LED-A would have rendered
    *"Never imported. MUSAI does not know who is enrolled"* directly above a table listing ten
    students. The states are:

    * **dated** — a timestamp, so the page can say *"as of 3 Aug"* and warn when it is old;
    * **undated** — students but no timestamp: MUSAI holds a roster and genuinely does not know
      when it arrived. That is *unknown*, and saying "never" instead is the same class of error as
      calling an unreadable field a finding;
    * **never** — no timestamp and nobody enrolled, which is the only case that may say "never".

    The day is the campus one, in the professor's language: `strftime("%b")` wrote "26 Dec" on a Spanish page.
    """
    at = course.gradebook_ingested_at
    if at is None:
        return {"gradebook_ingested_at": None, "gradebook_ingested_label": "",
                "gradebook_age_days": None, "gradebook_stale": False,
                "gradebook_state": "undated" if students else "never"}
    age = (datetime.utcnow() - at).days
    return {
        "gradebook_ingested_at": at,
        "gradebook_ingested_label": day_month(campus_time(at), lang),
        "gradebook_age_days": age,
        "gradebook_stale": age >= GRADEBOOK_STALE_DAYS,
        "gradebook_state": "dated",
    }


# ── Grades ────────────────────────────────────────────────────────────────────
@router.get("/{course_id}/grades", response_class=HTMLResponse)
def grades_page(request: Request, course_id: int, view: str = "summary"):
    """The professor's course Gradebook and its existing grading tools."""
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not dates_and_gradebook(professor, course):
            # A catalog-only course's Grades tab opens its grading workspace, so only a typed URL
            # lands here, where "Refresh from Moodle" and the tools menu answered a silent 409.
            # Send it where the tab goes.
            return RedirectResponse(f"/courses/{course_id}/workspace/grading", status_code=303)
        state = _course_state(sess, course)
        freshness = _gradebook_freshness(course, state["students"], current(request))
        if view != "tools":
            sheet = gradebook_sheet.build_sheet(sess, course, partials=state["partials"],
                                               activities=state["activities"], view=view)
            filters = gradebook_sheet.filter_sheet(sheet, course_id, request.query_params, passing.mark(sess, course))
            return templates.TemplateResponse(request=request, name="gradebook_sheet.html", context={
                "course": course, "tab_badges": _tab_badges(state), "students": state["students"],
                "exam_registrations_url": course_board_url(course),
                "gradebook_csrf": activity_views.csrf(professor.id, course.id, "gradebook"),
                **freshness, **sheet, **filters,
            }, headers={"Cache-Control": "private, no-store"})
        rows = []
        for preview in sega_preview.periods(sess, course, state["partials"], state["activities"]):
            rows.append({**preview,
                         "n_computed": preview.get("captured", len(preview["students"])),
                         "n_uploaded": sum(1 for grade in preview["students"] if grade.get("saved"))})
        grading_notes = sess.exec(select(Activity.name, Student.full_name, Grade.note)
                                  .join(Grade, Grade.activity_id == Activity.id)
                                  .join(Student, Student.id == Grade.student_id)
                                  .where(Activity.course_id == course.id, Grade.note.contains("AI grading: "))
                                  .order_by(Activity.name, Student.full_name)).all()

    return templates.TemplateResponse(request, "course_grades.html", {
        "request": request,
        "course": course,
        "rows": rows,
        "grading_notes": grading_notes,
        "sega_periods": PERIODS,
        "exam_registrations_url": course_board_url(course),
        "special_periods": SPECIAL_PERIODS,
        "configured_periods": {row["period"] for row in rows},
        "tab_badges": _tab_badges(state),
        **state,
        **freshness,
    }, headers={"Cache-Control": "private, no-store"})


@router.get("/{course_id}/grades/sega-preview", response_class=HTMLResponse)
def gradebook_sega_preview(request: Request, course_id: int,
                           period_id: list[int] | None = Query(None), selection: str = "selected"):
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        state = _course_state(sess, course)
        partials = {partial.id: partial for partial in state["partials"]}
        requested = set(period_id or [])
        if not requested <= set(partials):
            raise HTTPException(404, "No such grading period in this course.")
        if selection not in {"selected", "all"}:
            raise HTTPException(400, "Choose the grading periods to preview.")
        selected = [p for p in partials.values() if selection == "all" or p.id in requested]
        previews = sega_preview.periods(sess, course, selected, state["activities"])
    return templates.TemplateResponse(request=request, name="gradebook_sega_preview.html", context={
        "course": course, "previews": previews,
        "exam_registrations_url": course_board_url(course),
    }, headers={"Cache-Control": "private, no-store"})


@router.get("/{course_id}/grades/matrix", response_class=HTMLResponse)
def grade_matrix_page(request: Request, course_id: int):
    """Experimental whole-course spreadsheet, with no server-side write path.

    The professor can change raw cells to explore the result in the browser, then reset the
    draft.  Nothing in this route accepts a form or commits a session; Moodle and MUSAI remain
    untouched while the interaction model is being tested.
    """
    with Session(engine, expire_on_commit=False) as sess:
        course = my_course(request, sess, course_id)
        state = _course_state(sess, course)
        matrix = build_grade_matrix(sess, course, lang=current(request))

    return templates.TemplateResponse(request, "course_grade_matrix.html", {
        "request": request,
        "course": course,
        "tab_badges": _tab_badges(state),
        **state,
        **matrix,
    })


@router.get("/{course_id}/export.xlsx")
def export_xlsx(request: Request, course_id: int):
    """Download the styled evidence workbook for this group.

    🔴 Scoped like every other course route, and this one more urgently than most: the
    workbook contains the roster — names, matrículas and grades of real students.
    """
    with Session(engine) as sess:
        course = my_course(request, sess, course_id)
        group = course.group_code
    data = workbook_bytes(course_id)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", group)
    return Response(
        content=data,
        media_type=XLSX_MIME,
        headers={"Content-Disposition": f'attachment; filename="MUSAI_{safe}_resumen.xlsx"'},
    )


# ── Course Assistant: activity periods and categories ─────────────────────────
MAPPING_TTL_HOURS = 2


def _mapping_page(request, course, *, proposal=None, token="", error="", status=200):
    from musai.grading import mapping_prompt
    from musai.web.routes_content import _csrf

    with Session(engine) as sess:
        state = mapping_prompt.course_state(sess, course.id)
        professor_id = course.professor_id
    return templates.TemplateResponse(request, "course_mapping_proposal.html", {
        "request": request, "course": course, "proposal": proposal, "token": token, "error": error,
        "periods": state["periods"], "categories": state["categories"],
        "csrf": _csrf(professor_id, course.id),
    }, status_code=status)


def _mapping_proposal(sess, course_id, token):
    from datetime import datetime, timedelta

    from musai.models import GradebookProposal

    row = sess.get(GradebookProposal, token) if len(token) == 32 else None
    if (row is None or row.course_id != course_id or row.payload.get("kind") != "mapping"
            or row.created_at < datetime.utcnow() - timedelta(hours=MAPPING_TTL_HOURS)):
        raise HTTPException(404, "This proposal has expired or was already saved.")
    return row


@router.get("/{course_id}/activities/proposal/{token}", response_class=HTMLResponse)
def mapping_review(request: Request, course_id: int, token: str):
    with Session(engine, expire_on_commit=False) as sess:
        _, course = owned_course(request, sess, course_id, allow_catalog=True)
        proposal = _mapping_proposal(sess, course_id, token).payload
    return _mapping_page(request, course, proposal=proposal, token=token)


@router.post("/{course_id}/activities/proposal/{token}")
def mapping_confirm(request: Request, course_id: int, token: str, csrf: str = Form(..., max_length=100),
                    decision: Literal["approve", "decline"] = Form("approve")):
    import hmac

    from musai.assistant import course_mapping
    from musai.web.routes_content import _csrf

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = owned_course(request, sess, course_id, allow_catalog=True)
        if not hmac.compare_digest(csrf.encode(), _csrf(professor.id, course.id).encode()):
            raise HTTPException(403, "Reload the page and try again.")
        row = _mapping_proposal(sess, course_id, token)
        payload = row.payload
        if decision == "decline" or not payload["changes"]:
            sess.delete(row)
            sess.commit()
            # A chat proposal's card stops offering Approve and this (now gone) review link.
            course_mapping.settle(payload.get("chat_job"), owner=professor.email, token=token, saved=False)
            return RedirectResponse(f"/courses/{course_id}", status_code=303)
        error = apply_mapping(sess, professor, course, row)
        if error:
            return _mapping_page(request, course, proposal=payload, token=token, error=error, status=409)
        course_mapping.settle(payload.get("chat_job"), owner=professor.email, token=token, saved=True)
    return RedirectResponse(f"/courses/{course_id}/activities?saved=1", status_code=303)


def apply_mapping(sess, professor, course, row) -> str:
    """Save an approved mapping proposal: "" when saved, else why not (shown with `msg`).

    Shared by the review page and the chat card (task 23 step 3). Refuses when any activity moved
    since the proposal, so an approval always saves exactly the from → to the professor saw.
    """
    from musai import audit
    from musai.assistant import course_mapping
    from musai.grading import mapping_changes, mapping_prompt

    changes = row.payload["changes"]
    state = mapping_prompt.course_state(sess, course.id)
    if any(state["activities"].get(change["activity"], {}).get("period") != change["from"]["period"]
           or state["activities"][change["activity"]]["category"] != change["from"]["category"]
           for change in changes):
        return course_mapping.CHANGED
    wanted = [(sess.get(Activity, change["activity"]), change["to"]["period"], change["to"]["category"])
              for change in changes]
    try:
        mapping_changes.apply(sess, course.id, wanted)
    except mapping_changes.MappingError as exc:
        sess.rollback()
        return str(exc)
    audit.log(sess, "activity_mapping_changed", actor=professor.email, env=course.moodle_env,
              target=str(course.id), dry_run=False,
              detail={"source": "course_assistant", "changes": [
                  {"activity": c["activity"], "name": c["name"], "from": c["from"], "to": c["to"]} for c in changes]})
    sess.delete(row)
    sess.commit()
    return ""
