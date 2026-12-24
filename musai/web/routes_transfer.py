"""Map courses from Moodle, back a course up, restore an archive into it.

The three things a professor does on their first morning with MUSAI, in the order they do them.

⚠️ **Job progress lives at `/work/{id}`, not `/jobs/{id}`.** The latter is the publish router's
(`routes_build.py:120`) and is scoped to a different job kind; two pollers on one path would
each render the other's jobs as an empty box forever.

🔴 **Every route resolves its course through `deps.owned_course`.** With two professors sharing
one database, `sess.get(Course, id)` is a course-id enumeration away from acting on somebody
else's group — and the action on the other end of these routes deletes course contents.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlmodel import Session, select

from musai import activitysync, checklists, jobs, mapping, my_courses, transfer
from musai.automation._log import safe_summary
from musai.automation.credentials import CredentialsMissing
from musai.automation.moodle_direct import SignInRefused, trouble
from musai.db import engine
from musai.models import Course, JobRequest, Professor, Semester
from musai.moodle_spaces import CAPACITACION, PORTAL, course_host, source_host, source_preferences
from musai.professors import MOODLE, courses_owned_by, credential_status, store_credential
from musai.security import vault
from musai.semesters import ensure_current_semester, ensure_semester, resolve_semester, semester_label, semester_window
from musai.web.deps import current_professor, owned_course

router = APIRouter(tags=["transfer"])
# Same logger the rest of the app writes to, so these lines reach the hosting logs.
_browser_log = logging.getLogger("uvicorn.error")


def _templates():
    from musai.web.app import templates

    return templates


def _work_context(request: Request, job: dict, *, job_id: int | None, kind: str = "") -> dict:
    """The one place `work_progress.html` is given its context.

    Both entry points (starting a job, and polling it) go through here so the checklist, the
    duration and the poll-stop condition cannot be computed one way on the first render and a
    different way on the second — which is exactly how a card starts flickering between two
    states halfway through a fifteen-minute restore.

    🔴 …and that guarantee had a hole, because `kind` arrived as an ARGUMENT. `_job_fragment`
    passed `restore_check`; `/work/{id}` passed nothing and fell through to the stored
    `course_restore:check`. So the first render and every later one disagreed, and the restore's
    confirm button — gated on `kind == 'restore_check'` — existed only until the first poll.
    The kind is now DERIVED from the job through `checklists.display_kind`, and the argument is a
    fallback for the one case with no job at all (an error fragment). A value the two entry points
    can each supply differently is not single-sourced just because it is read in one function.
    """
    stored = (job or {}).get("kind", "")
    kind = checklists.display_kind(stored) if stored else kind
    running = bool(job and job.get("running") and not job.get("stale"))
    return {
        "request": request,
        "job": job,
        "kind": kind,
        # 🔴 Stop polling the moment the job is terminal. A poller with no stop condition
        # hammers the server forever on a page nobody closed.
        "job_id": job_id if running else None,
        "checklist": checklists.progress(kind, (job.get("result") or {}).get("steps"),
                                         running=running),
        "duration": checklists.duration(kind),
    }


def _job_fragment(request: Request, job_id: int | None, owner: str, *,
                  error: str = "", kind: str = ""):
    job = jobs.get(job_id, owner=owner) if job_id else {
        "status": "failed", "running": False, "result": {"error": error, "steps": []}}
    return _render_work(request, job, job_id=job_id, kind=kind)


def _render_work(request: Request, job: dict, *, job_id: int | None, kind: str = ""):
    context = _work_context(request, job, job_id=job_id, kind=kind)
    headers = {"Cache-Control": "private, no-store"}
    if context["kind"] == "activity_import" and job["status"] == "done":
        sync = job["result"].get("activity_sync", {})
        if sync.get("status") == "synced":
            headers["HX-Trigger-After-Swap"] = f"musai-activities-synced-{sync['course_id']}"
    if context["kind"] == "map_courses" and not context["job_id"]:
        headers["HX-Trigger-After-Swap"] = "musai-courses-refreshed"
    if context["kind"] == "gradebook_import" and job["status"] == "done":
        headers["HX-Trigger-After-Swap"] = f"musai-gradebook-imported-{job['params']['target']}"
    return _templates().TemplateResponse(request=request, name="work_progress.html",
                                         context=context, headers=headers)


@router.get("/work/{job_id}", response_class=HTMLResponse)
def work_progress(request: Request, job_id: int):
    """Poll one job. Returns 404 for a job that is not yours — see `jobs.get`."""
    with Session(engine) as sess:
        prof = current_professor(request, sess)
    job = jobs.get(job_id, owner=prof.email)
    if job is None:
        return HTMLResponse(
            '<div class="card p-5 text-sm text-muted">No such job.</div>', status_code=404)
    return _render_work(request, job, job_id=job_id)


#: How long one hold request stays open, and how often it looks at the jobs table meanwhile.
HOLD_SECONDS = 25
HOLD_CHECK_SECONDS = 2


def _signed_in_email(request: Request) -> str:
    with Session(engine) as sess:
        return current_professor(request, sess).email


@router.get("/work-hold")
async def hold_while_working(request: Request):
    """Stay open while this professor has a job in flight, so the server keeps its CPU.

    🔴 Replit Autoscale gives the machine CPU only while a request is being answered. Jobs run
    on threads of this process, and the progress pages ask for news every one to three seconds
    with requests that finish at once, so between them a browser job got almost no CPU: the
    first cloud sign-in check sat at "Signing in…" for over five minutes (December 13, 2026).
    While a progress page is showing, `base.html` keeps one of these open: it answers when the
    professor's jobs are finished, or after `HOLD_SECONDS`, and the page asks again.

    Answers `{"running": bool}`. Reads only the professor's own jobs and writes nothing.
    """
    email = await run_in_threadpool(_signed_in_email, request)
    deadline = time.monotonic() + HOLD_SECONDS
    while True:
        running = await run_in_threadpool(jobs.has_live_job, email)
        if not running or time.monotonic() >= deadline or await request.is_disconnected():
            return JSONResponse({"running": running}, headers={"Cache-Control": "no-store"})
        await asyncio.sleep(HOLD_CHECK_SECONDS)


# ── mapping ───────────────────────────────────────────────────────────────────
@router.post("/courses/map", response_class=HTMLResponse)
def map_courses(request: Request, semester: str | None = Form(None), source: str = Form("")):
    """Read this professor's live dashboard and create their `Course` rows for the semester."""
    with Session(engine) as sess:
        prof = current_professor(request, sess)
        current = ensure_current_semester(sess)
        sem = resolve_semester(sess, semester) if semester else current
        enabled, _ = source_preferences(sess, prof)
        host = source_host(source) if source else (enabled[0] if len(enabled) == 1 else "")
        if host not in enabled:
            return _job_fragment(request, None, prof.email, kind=jobs.MAP_COURSES,
                                 error="Choose one of your Moodle spaces in Settings.")
        if sem is None or (host == PORTAL and sem.id != current.id):
            return _job_fragment(request, None, prof.email, kind=jobs.MAP_COURSES,
                                 error="Choose the current period to refresh from Campus Virtual.")
        prof_id, email, sem_id, sem_name = prof.id, prof.email, sem.id, sem.name

    job_id = start_course_refresh(prof_id, email, sem_id, sem_name, [host])
    return _job_fragment(request, job_id, email, kind=jobs.MAP_COURSES)


def start_course_refresh(professor_id: int, email: str, semester_id: int, semester_name: str,
                         sources: list[str]) -> int:
    already = jobs.running_for(email, jobs.MAP_COURSES)
    if already:
        return already["id"]

    return jobs.start(
        jobs.MAP_COURSES, owner=email,
        params={"semester": semester_name, "target": ", ".join(sources), "sources": sources,
                "source": sources[0] if len(sources) == 1 else ""},
        work=lambda jid: _refresh_sources(jid, professor_id, semester_id, semester_name, sources),
    )


def _refresh_sources(job_id: int, professor_id: int, semester_id: int, semester_name: str,
                     sources: list[str]) -> dict:
    if len(sources) == 1:
        return _map_work(job_id, professor_id, semester_id, semester_name, source=sources[0])

    results, others, upcoming, refused = [], [], {}, False
    for source in sources:
        result = _map_work(job_id, professor_id, semester_id, semester_name, source=source)
        results.append({"source": source, "ok": result["ok"], "error": result.get("error"), "empty": bool(result.get("empty")),
                        "created": result.get("created", 0), "updated": result.get("updated", 0),
                        "unchanged": result.get("unchanged", 0), "removed": result.get("removed", 0)})
        others += result.get("others", [])
        refused = refused or bool(result.get("refused_password"))
        for term in result.get("upcoming", []):
            seen = upcoming.setdefault(term["semester_name"], {**term, "created": 0, "total": 0})
            seen["created"] += term["created"]
            seen["total"] += term["total"]
        jobs.update(job_id, result={"source_results": results})
        if refused:
            break  # every space uses the same password, and repeated wrong tries can lock the account

    return {"ok": any(row["ok"] for row in results), "source_results": results if len(results) > 1 else [],
            "refused_password": refused,
            "error": results[-1]["error"] if refused else None,
            "semester": semester_name, "upcoming": list(upcoming.values()), "others": others[:MAX_OTHERS],
            **{key: sum(row[key] for row in results) for key in ("created", "updated", "unchanged", "removed")}}


def lock_courses(sess: Session, professor_id: int) -> None:
    """One writer at a time for a professor's course list, so two refreshes never add the same course twice."""
    sess.rollback()  # the lock has to be the first thing in its transaction
    if engine.dialect.name == "sqlite":
        sess.connection().exec_driver_sql("BEGIN IMMEDIATE")
    else:
        sess.exec(select(Professor.id).where(Professor.id == professor_id).with_for_update()).one()


def _password_refused(professor_id: int) -> None:
    from musai.professors import mark_used

    with Session(engine) as sess:
        mark_used(sess, professor_id, "moodle", ok=False)


def _map_work(job_id: int, professor_id: int, semester_id: int, semester_name: str, *,
              source: str = PORTAL) -> dict:
    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine) as sess:
        prof = sess.get(Professor, professor_id)

    try:
        tiles = mapping.read_tiles(prof, source=source, headless=True, on_step=step)
    except CredentialsMissing as e:
        # No stored Moodle password. An answer, not a crash — and the message already names
        # where to fix it.
        return {"ok": False, "error": str(e), "refused": True}
    except Exception as exc:
        # Playwright errors can contain the AJAX session key. Store the selected host and a
        # safe error type, and give the professor one action to take.
        _browser_log.warning("Course read failed on %s: %s", source, safe_summary(exc))
        if isinstance(exc, SignInRefused):
            _password_refused(professor_id)
        return {"ok": False, "refused_password": isinstance(exc, SignInRefused), "error": trouble(exc, source)}

    if not tiles:
        # An empty dashboard is a real state (a professor between semesters), not a crash — but
        # it is also what a silently-failed login looks like, so it is reported as neither
        # success nor failure but as a fact with the account named.
        return {"ok": False, "created": 0, "empty": True,
                "error": f"Signed in to {source}, but Moodle listed no courses. "
                         "Your saved courses are still here."}

    with Session(engine) as sess:
        period = sess.get(Semester, semester_id)
        if period is None:
            return {"ok": False, "error": "The selected academic period is unavailable."}
        out = my_courses.left_out(sess, professor_id)
        seen = len(tiles)
        tiles = [tile for tile in tiles if (source_host(tile.server), str(tile.idc)) not in out]
        kept_out = seen - len(tiles)
        later, others = {}, []
        if source != PORTAL:
            mine = [course for course in courses_owned_by(sess, professor_id) if course_host(course) == source]
            tiles, later, others = mapping.by_term(
                tiles, semester_name, current=period.name == semester_window()[0],
                known={str(course.moodle_course_id) for course in mine if course.semester_id == semester_id},
                elsewhere={str(course.moodle_course_id) for course in mine if course.semester_id != semester_id})
        plan, counts = _save_courses(sess, professor_id, semester_id, tiles, source)
        upcoming = []
        for name, courses in sorted(later.items()):
            _, added = _save_courses(sess, professor_id, ensure_semester(sess, name).id, courses, source)
            upcoming.append({"semester_name": name, "created": added["created"], "total": len(courses)})

    step(f"{counts['created']} new · {counts['updated']} updated · {counts['unchanged']} unchanged")
    with Session(engine) as sess:
        from musai.professors import mark_used

        mark_used(sess, professor_id, "moodle", ok=True)

    for row in ({"semester_name": semester_name, "created": counts["created"]}, *upcoming):
        step(f"{row['semester_name']}: {row['created']} course(s) added")
    if plan.vanished:
        # Reported, never acted on — deleting a Course takes its grades with it.
        step(f"⚠ {len(plan.vanished)} previously mapped course(s) are not on the dashboard "
             f"today; they were kept.")
    return {"ok": True, **counts, "semester": semester_name, "source": source,
            "groups": [t.group_code for t in plan.new], "upcoming": upcoming, "removed": kept_out,
            "others": [tile.as_dict() for tile in others[:MAX_OTHERS]]}


#: Courses of other terms listed after a refresh, the most recent first.
MAX_OTHERS = 40


def _save_courses(sess: Session, professor_id: int, semester_id: int, tiles: list, source: str):
    """Match these Moodle courses with the ones in this term, add the new ones and save. `(plan, counts)`."""
    lock_courses(sess, professor_id)
    existing = [course for course in courses_owned_by(sess, professor_id, semester_id=semester_id)
                if (course_host(course) != CAPACITACION if source == PORTAL else course_host(course) == source)]
    plan = mapping.plan_mapping(tiles, existing)
    return plan, mapping.apply_mapping(sess, plan, professor_id=professor_id, semester_id=semester_id)


@router.post("/courses/bring")
def bring_courses(request: Request, semester: str = Form(""), username: str = Form(""), password: str = Form("")):
    """My courses → "Save and get my courses": keep the Moodle password if one was typed, then read the spaces."""
    from musai.web.app import _cockpit

    with Session(engine) as sess:
        prof = current_professor(request, sess)
        current = ensure_current_semester(sess)
        enabled, _ = source_preferences(sess, prof)
        portal = PORTAL in enabled
        period = (resolve_semester(sess, semester) if semester and not portal else None) or current
        error = "" if enabled else "Choose at least one supported UACH Moodle space."
        if not error and (username or password):
            try:
                store_credential(sess, prof.id, MOODLE, username=username, password=password)
            except (vault.VaultUnavailable, ValueError) as exc:
                error = str(exc)
        elif not error and not credential_status(sess, prof.id)[MOODLE]["stored"]:
            error = "Save your Moodle password before refreshing courses."
        prof_id, email, period_id, name = prof.id, prof.email, period.id, period.name
    if error:
        return _cockpit(request, semester or None, error=error, username=username)
    job_id = start_course_refresh(prof_id, email, period_id, name, [PORTAL] if portal else enabled)
    return RedirectResponse(f"/?semester={quote(name)}&refresh_job={job_id}", status_code=303)


@router.post("/courses/bring/{job_id}/others")
def add_other_courses(request: Request, job_id: int, course: list[str] = Form([])):
    """Add courses a refresh left out because their Moodle dates are from another term.

    They come from that refresh's own result, so nothing typed into the form becomes a course.
    """
    with Session(engine) as sess:
        prof = current_professor(request, sess)
        job = jobs.get(job_id, owner=prof.email)
        if job is None or job["kind"] != jobs.MAP_COURSES or job["running"]:
            return RedirectResponse("/", status_code=303)
        result = job.get("result") or {}
        period = ensure_semester(sess, result["semester"]) if result.get("others") else ensure_current_semester(sess)
        prof_id, period_id, name = prof.id, period.id, period.name
        chosen: dict[str, list] = {}
        for data in result.get("others") or []:
            tile = mapping.Tile.from_dict(data)
            host = source_host(tile.server)
            if f"{host}:{tile.idc}" in course:
                chosen.setdefault(host, []).append(tile)
        for host, tiles in chosen.items():
            _save_courses(sess, prof_id, period_id, tiles, host)
    return RedirectResponse(f"/?semester={quote(name)}", status_code=303)


# ── the transfer page ─────────────────────────────────────────────────────────
@router.get("/courses/{course_id}/transfer", response_class=HTMLResponse)
def transfer_page(request: Request, course_id: int, notice: str = "", error: str = ""):
    with Session(engine) as sess:
        prof, course = owned_course(request, sess, course_id, allow_testing=True)
        email = prof.email
        archive = transfer.last_backup_for(prof, course)
        info = transfer.describe_archive(archive) if archive else None
    return _templates().TemplateResponse(
        request, "course_transfer.html",
        {
            "request": request,
            "course": course,
            "professor": prof,
            "last_backup": info,
            "last_backup_path": str(archive) if archive else "",
            "last_backup_url": (f"/courses/{course.id}/backup/download?file={quote(archive.name)}"
                                if archive else ""),
            "notice": notice,
            "error": error,
            "recent": jobs.recent(owner=email, limit=6),
            "max_mb": transfer.MAX_UPLOAD_BYTES // 1_048_576,
        },
    )


# ── backup ────────────────────────────────────────────────────────────────────
@router.post("/courses/{course_id}/backup", response_class=HTMLResponse)
def start_backup(request: Request, course_id: int):
    with Session(engine) as sess:
        prof, course = owned_course(request, sess, course_id, allow_testing=True)
        prof_id, email, cid = prof.id, prof.email, course.id

    already = jobs.running_for(email, jobs.COURSE_BACKUP, target=cid)
    if already:
        return _job_fragment(request, already["id"], email, kind=jobs.COURSE_BACKUP)

    job_id = jobs.start(
        jobs.COURSE_BACKUP, owner=email,
        params={"target": cid, "group": course.group_code},
        work=lambda jid: _backup_work(jid, prof_id, cid),
    )
    return _job_fragment(request, job_id, email, kind=jobs.COURSE_BACKUP)


def _backup_work(job_id: int, professor_id: int, course_id: int, expect: dict | None = None) -> dict:
    """`expect`: the Moodle course and space a chat card offered; the job refuses if the mapping changed since."""
    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine) as sess:
        prof = sess.get(Professor, professor_id)
        course = sess.get(Course, course_id)
    if expect is not None and transfer.target_of(course) != expect:
        return {"ok": False, "error": transfer.MOVED, "refused": True}

    try:
        result = transfer.run_backup(prof, course, on_step=step, headless=True)
    except transfer.TransferRefused as e:
        # A refusal is an answer, not a crash. Letting it reach the generic handler in
        # `jobs.start` renders it as "ERROR: TransferRefused: …" — the class name is noise to
        # a professor and the framing tells her something broke when in fact MUSAI declined to
        # act and nothing happened.
        return {"ok": False, "error": str(e), "refused": True}

    if result.get("file"):
        # The receipt downloads the archive it describes, not whichever is newest later.
        result["download"] = f"/courses/{course_id}/backup/download?file={quote(Path(result['file']).name)}"
    return result


@router.get("/courses/{course_id}/backup/download")
def download_backup(request: Request, course_id: int, file: str = ""):
    """Hand the professor the `.mbz` on disk. The file is theirs — it came out of their course.

    `file` names the archive a receipt describes; without it, the newest backup MUS+AI made.
    Uploaded archives are never offered here."""
    from fastapi.responses import FileResponse

    with Session(engine) as sess:
        prof, course = owned_course(request, sess, course_id, allow_testing=True)
        path = transfer.backup_named(prof, course, file) if file else transfer.last_backup_for(prof, course)
    if path is None or not path.is_file():
        return RedirectResponse(
            url=f"/courses/{course_id}/transfer?error={quote('No backup on disk for this course yet.')}",
            status_code=303)
    return FileResponse(str(path), filename=path.name,
                        media_type="application/octet-stream")


# ── restore ───────────────────────────────────────────────────────────────────
@router.post("/courses/{course_id}/restore/check", response_class=HTMLResponse)
async def restore_check(request: Request, course_id: int, archive: UploadFile = File(None),
                        use_last: str = Form("")):
    """Upload the archive and run the read-only pre-flight. Nothing is written to Moodle.

    The upload happens here rather than at restore time on purpose: reading the archive is what
    makes the pre-flight able to say *"this is INGLES IV, 106 activities, no user data"*, and a
    file that turns out not to be a backup should cost a second, not ten minutes.
    """
    with Session(engine) as sess:
        prof, course = owned_course(request, sess, course_id, allow_testing=True)
        prof_id, email, cid = prof.id, prof.email, course.id

        try:
            if use_last:
                path = transfer.last_backup_for(prof, course)
                if path is None:
                    raise transfer.TransferRefused("There is no earlier archive on disk.")
            else:
                if archive is None or not archive.filename:
                    raise transfer.TransferRefused("Choose a `.mbz` backup file first.")
                path = transfer.save_upload(prof, archive.filename, await archive.read())
        except transfer.TransferRefused as e:
            return _job_fragment(request, None, email, error=str(e))

    job_id = jobs.start(
        jobs.COURSE_RESTORE + ":check", owner=email,
        params={"target": cid, "archive": str(path), "group": course.group_code},
        work=lambda jid: _check_work(jid, prof_id, cid, str(path)),
    )
    return _job_fragment(request, job_id, email, kind="restore_check")


def _check_work(job_id: int, professor_id: int, course_id: int, path: str) -> dict:
    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine) as sess:
        prof = sess.get(Professor, professor_id)
        course = sess.get(Course, course_id)

    info = transfer.describe_archive(path)
    step(f"Archive: {info['fullname']} · {info['activities']} activities · "
         f"{info['mb']} MB · users={'YES' if info['includes_users'] else 'no'}")

    pf = transfer.preflight(prof, course, path, headless=True, on_step=step)
    if pf.ok:
        step(f"Target reads as {pf.target_name!r} and currently holds "
             f"{pf.target_activities} activities across {pf.target_sections} sections")
    else:
        step(f"REFUSED: {pf.refusal}")
    return {
        "ok": pf.ok,
        "preflight": pf.as_dict(),
        "archive": info,
        "archive_path": path,
        "course_id": course_id,
        "confirm_url": f"/courses/{course_id}/restore" if pf.ok else "",
        "error": "" if pf.ok else pf.refusal,
    }


@router.post("/courses/{course_id}/restore", response_class=HTMLResponse)
def start_restore(request: Request, course_id: int,
                  archive_path: str = Form(...), preflight_job: int = Form(...),
                  force: str = Form("")):
    """🔴 The live one. Deletes the course's contents, then restores the archive into it."""
    with Session(engine) as sess:
        prof, course = owned_course(request, sess, course_id, allow_testing=True)
        prof_id, email, cid = prof.id, prof.email, course.id

    # The archive is the one the safety check read, and a check made in the Course Assistant is finished there,
    # where the typed confirmation and the safety backup are (Codex, December 21, 2026).
    check = jobs.get(preflight_job, owner=email) or {}
    params = check.get("params") or {}
    if params.get("via") == "course_assistant":
        return _job_fragment(request, None, email, error=transfer.CHAT_CHECK)
    if not params.get("archive") or params["archive"] != archive_path:
        return _job_fragment(request, None, email, error=transfer.CHANGED)

    already = jobs.running_for(email, jobs.COURSE_RESTORE, target=cid)
    if already:
        # 🔴 The double-click guard. A second restore into a course the first is still writing
        # deletes what the first just wrote, and `restore.py`'s own post-restore count is
        # unreliable enough that neither run would report it honestly.
        return _job_fragment(request, already["id"], email, kind=jobs.COURSE_RESTORE)
    if jobs.course_busy(cid):
        return _job_fragment(request, None, email, error=jobs.COURSE_BUSY)

    job_id = jobs.start(
        jobs.COURSE_RESTORE, owner=email,
        params={"target": cid, "group": course.group_code, "archive": archive_path},
        work=lambda jid: _restore_work(jid, prof_id, cid, archive_path, preflight_job,
                                       bool(force)), writes=cid,
    )
    return _job_fragment(request, job_id, email, kind=jobs.COURSE_RESTORE)


def _restore_work(job_id: int, professor_id: int, course_id: int, path: str,
                  preflight_job: int, force: bool) -> dict:
    def step(msg: str) -> None:
        jobs.update(job_id, step=msg)

    with Session(engine) as sess:
        prof = sess.get(Professor, professor_id)
        course = sess.get(Course, course_id)
        job = sess.get(JobRequest, job_id)
    asked_at = job.created_at.replace(tzinfo=timezone.utc).timestamp() if job else None

    try:
        result = transfer.run_restore(prof, course, path, preflight_job_id=preflight_job,
                                      on_step=step, headless=True, force=force, asked_at=asked_at)
    except transfer.TransferRefused as e:
        # A refusal is not a crash: nothing was uploaded and the course is untouched. Reported
        # as a failed job so the row and the audit trail both carry it.
        step(f"REFUSED: {e}")
        return {"ok": False, "error": str(e), "refused": True}

    if result.get("ok") and result.get("restored"):
        result["activity_sync"] = activitysync.after_write(
            engine, job_id, professor_id, course, lambda: activitysync.read(course, prof, on_step=step),
        )
    result["course_url"] = result.get("course_url") or (
        f"https://{course.moodle_server or 'virtual3'}.uach.mx/course/view.php"
        f"?id={course.moodle_course_id}")
    return result


@router.get("/semester-label/{name}")
def semester_label_json(name: str):
    """Tiny helper the templates use to print `Ago–Dic 2026` next to `2026-2`."""
    return {"name": name, "label": semester_label(name)}
