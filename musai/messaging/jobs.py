"""Background job for the Messaging Hub.

Same shape as `coursedates/jobs.py`: a browser run takes a minute, so it cannot sit inside an
HTTP request, and the page shows the REAL steps the browser reports rather than a canned
animation. What differs is the gate — `SEND` is the only action in MUSAI whose effect reaches
students, so the refusals live *before* the thread starts, where they can still be shown to
the person who pressed the button.
"""

import json
import threading
import traceback
from datetime import datetime, timedelta

from sqlalchemy import update
from sqlmodel import Session, select

from musai.automation._log import describe_exception, logger as log
from musai.automation.credentials import CredentialsMissing, resolve_for_professor
from musai.automation.messaging import CourseSend, MessagingRefused, RosterStale, body_hash
from musai.config import settings
from musai.db import engine
from musai.jobs import STALE_AFTER_S, update as update_job
from musai.messaging import store
from musai.models import Course, JobRequest, Professor
from musai.moodle_spaces import PORTAL, course_host

KIND = "messaging"
COURSE_SEND = "course_message"
DRYRUN, SEND = "dryrun", "send"


def _update(job_id: int, **fields) -> None:
    update_job(job_id, bind=engine, **fields)


def get_job(job_id: int) -> dict | None:
    with Session(engine) as sess:
        job = sess.get(JobRequest, job_id)
        if not job or job.kind not in (KIND, COURSE_SEND):
            return None
        return _shape(job)


def _shape(job: JobRequest) -> dict:
    return {"id": job.id, "kind": job.kind, "status": job.status, "owner": job.requested_by,
            "created_at": job.created_at, "finished_at": job.finished_at,
            "stale": job.status in ("pending", "running")
            and (datetime.utcnow() - job.created_at).total_seconds() > STALE_AFTER_S,
            "result": json.loads(job.result_json or "{}"),
            "params": json.loads(job.params_json or "{}")}


def course_sends(sess: Session, course_id: int, owner: str):
    rows = sess.exec(select(JobRequest).where(
        JobRequest.kind == COURSE_SEND, JobRequest.requested_by == owner,
    ).order_by(JobRequest.id.desc()))
    for row in rows:
        job = _shape(row)
        if job["params"].get("course_id") == course_id:
            yield job


def start_selected(course_id: int, *, professor_id: int, owner: str, request_id: str,
                   confirmed: bool, body: str, matriculas: list[str]) -> int:
    if not confirmed:
        raise MessagingRefused("Confirm the recipients before sending.")
    body = body.strip()
    if not body:
        raise MessagingRefused("Enter a message.")
    selected = set(matriculas)
    if not selected:
        raise MessagingRefused("Select at least one student.")

    with Session(engine, expire_on_commit=False) as sess:
        # Serialize reservations for this course on SQLite and PostgreSQL.
        locked = sess.execute(update(Course).where(
            Course.id == course_id, Course.professor_id == professor_id,
        ).values(id=Course.id)).rowcount
        professor = sess.get(Professor, professor_id)
        course = sess.get(Course, course_id)
        if locked != 1 or professor is None or professor.email != owner or course.catalog_only:
            raise MessagingRefused("The course is no longer available.")
        host = course_host(course)
        if not host or host == PORTAL or not (course.moodle_course_id or "").isdigit():
            raise MessagingRefused("This course has no verified Moodle address.")

        digest = body_hash(body)
        earlier = list(course_sends(sess, course_id, owner))
        for job in earlier:
            params = job["params"]
            if params["request_id"] == request_id:
                if params["body"] == body and selected == {r["matricula"] for r in params["recipients"]}:
                    return job["id"]
                raise MessagingRefused("This form was already used. Confirm the new message before sending.")

        students = {s.matricula: s.full_name for s in store.enrolled_students(sess, course_id)}
        if not selected.issubset(students):
            raise MessagingRefused("The selected students have changed. Reload the roster and try again.")
        cutoff = datetime.utcnow() - timedelta(hours=store.REPEAT_WINDOW_HOURS)
        for job in earlier:
            params, result = job["params"], job["result"]
            if (params["body_hash"] != digest or params["host"] != host
                    or params["moodle_id"] != course.moodle_course_id
                    or selected.isdisjoint(r["matricula"] for r in params["recipients"])):
                continue
            if job["status"] in ("pending", "running") or (
                job["status"] == "failed" and result.get("dispatch_started")
            ):
                raise MessagingRefused("An earlier delivery is still pending or needs review. Check message history.")
            if job["status"] == "done" and (job["finished_at"] or job["created_at"]) >= cutoff:
                raise MessagingRefused("This message was already sent to at least one selected student.")

        for prior in store.recent_sends(sess, course_id, body):
            if prior.only_me:
                continue
            delivered = {r.matricula for r in prior.recipients if r.included and r.matricula}
            if not delivered or not selected.isdisjoint(delivered):
                raise MessagingRefused("This message was already sent to at least one selected student.")

        params = {"course_id": course_id, "request_id": request_id, "professor_id": professor_id,
                  "host": host, "moodle_id": course.moodle_course_id, "body": body, "body_hash": digest,
                  "all_students": selected == students.keys(),
                  "recipients": [{"matricula": number, "full_name": name}
                                 for number, name in students.items() if number in selected]}
        job = JobRequest(kind=COURSE_SEND, requested_by=owner, params_json=json.dumps(params))
        sess.add(job)
        sess.commit()
        job_id = job.id
    try:
        threading.Thread(target=_run_selected, args=(job_id, owner, params),
                         daemon=True, name=f"course-message-{job_id}").start()
    except RuntimeError:
        _update(job_id, status="failed", finished_at=datetime.utcnow(),
                result={"error": "The delivery worker could not start."})
    return job_id


def _run_selected(job_id: int, owner: str, params: dict) -> None:
    from musai.automation.messaging import send_message

    _update(job_id, status="running")
    selected = tuple(r["matricula"] for r in params["recipients"])
    dispatched = False

    def before_dispatch():
        nonlocal dispatched
        _update(job_id, result={"dispatch_started": True})
        dispatched = True

    try:
        with Session(engine, expire_on_commit=False) as sess:
            professor = sess.get(Professor, params["professor_id"])
            course = sess.get(Course, params["course_id"])
            if (professor is None or professor.email != owner or course is None
                    or course.professor_id != professor.id or course.catalog_only
                    or course_host(course) != params["host"] or course.moodle_course_id != params["moodle_id"]):
                raise MessagingRefused("The Moodle course changed before sending.")
            roster = tuple(dict.fromkeys(s.matricula for s in store.enrolled_students(sess, course.id)))
            if not set(selected).issubset(roster) or (params["all_students"] and set(selected) != set(roster)):
                raise MessagingRefused("The course roster changed before sending.")
        identity = resolve_for_professor(professor)
        selection = CourseSend(params["host"], identity, selected, params["all_students"])
        delivery = send_message(idc=params["moodle_id"], body=params["body"], expected_matriculas=roster,
                                dry_run=False, selection=selection, on_dispatch=before_dispatch)
        by_id = {r["moodle_user_id"]: r["matricula"] for r in delivery["recipients"]}
        receipts = {by_id[r["moodle_user_id"]]: r["msgid"]
                    for r in delivery.get("delivery_results", ()) if r["ok"]}
        _update(job_id, status="done" if delivery["ok"] else "failed", finished_at=datetime.utcnow(),
                result={"receipts": receipts, "delivery_unknown": bool(delivery.get("delivery_unknown"))})
    except (CredentialsMissing, MessagingRefused) as exc:
        _update(job_id, status="failed", finished_at=datetime.utcnow(),
                result={"error": str(exc), "delivery_unknown": dispatched,
                        **({"roster_stale": True} if isinstance(exc, RosterStale) and not dispatched else {})})
    except Exception as exc:
        log.error(f"Course message {job_id}: {type(exc).__name__}")
        _update(job_id, status="failed", finished_at=datetime.utcnow(),
                result={"error": "Moodle could not complete the request.", "delivery_unknown": dispatched})


def _run(job_id: int, course_id: int, action: str, purpose: str, body: str,
         only_me: bool, again: bool = False) -> None:
    from musai.automation.messaging import send_message
    from musai.messaging import store

    _update(job_id, status="running", step="Preparando…")
    try:
        with Session(engine, expire_on_commit=False) as sess:
            course = sess.get(Course, course_id)
            if course is None:
                raise RuntimeError(f"Course {course_id} not found.")
            if not course.moodle_course_id:
                raise RuntimeError(f"{course.group_code} no tiene id de curso en Moodle.")
            students = store.enrolled_students(sess, course_id)
            matriculas = [s.matricula for s in students]
            idc, label, host = course.moodle_course_id, course.group_code, course_host(course)

        # The test to yourself signs in to the course's own Moodle, not through the Campus Virtual portal
        # (down on December 20, 2026), and sends over AJAX, which refuses any recipient but the signed-in
        # account. Measured live that day on capacitacion, whose newer Moodle keeps the old form's
        # bulk-action menu disabled.
        direct = ({"direct_host": host, "transport": "ajax" if action == SEND else "auto"}
                  if only_me and host and host != PORTAL else {})
        # `only_me` deliberately bypasses the enrolment cross-check by passing no expected
        # roster: it is a test of the PATH, on a course whose enrolment is irrelevant to it.
        result = send_message(
            idc=idc, body=body,
            expected_matriculas=[] if only_me else matriculas,
            dry_run=(action != SEND), only_me=only_me, headless=True,
            group_label=label, on_step=lambda m: _update(job_id, step=m), again=again, **direct)

        with Session(engine, expire_on_commit=False) as sess:
            course = sess.get(Course, course_id)
            batch = store.record(sess, course=course, purpose=purpose, body=body,
                                 result=result)
            result["batch_id"] = batch.id

        result = {k: v for k, v in result.items() if k != "steps"}
        result["action"] = action
        _update(job_id, status="done" if result.get("ok") else "failed",
                finished_at=datetime.utcnow(), result=result)

    except MessagingRefused as e:
        # A rail said no. Recorded as a refusal, not a crash — the distinction matters when
        # somebody reads this back asking "did it go out?".
        log.warning(f"Messaging job {job_id} refused: {e}")
        _update(job_id, status="failed", finished_at=datetime.utcnow(),
                step=f"RECHAZADO: {e}",
                result={"ok": False, "refused": True, "error": str(e), "action": action})
    except Exception as e:
        message = describe_exception(e)
        tb = traceback.format_exc()
        log.error(f"Messaging job {job_id} failed: {message}\n{tb}")
        _update(job_id, status="failed", finished_at=datetime.utcnow(),
                step=f"ERROR: {message}",
                result={"ok": False, "error": message, "traceback": tb, "action": action})


def start(course_id: int, action: str, *, purpose: str, body: str,
          only_me: bool = False, confirm: str = "", again: bool = False,
          owner: str = "") -> int:
    """Validate every rail that can be checked without a browser, THEN start the thread.

    Refusing here rather than inside the job is deliberate: the person who pressed the button
    is still looking at the page, and a refusal they can read is worth more than one they
    have to go find in a job log.
    """
    from musai.messaging import store

    if action not in (DRYRUN, SEND):
        raise ValueError(f"Unknown action {action!r}.")
    if not (body or "").strip():
        raise MessagingRefused("El mensaje está vacío.")

    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        if course is None:
            raise MessagingRefused("No encuentro el curso.")

        if action == SEND:
            # Legacy bulk sends require both the runner setting and the exact group code.
            # The current Messages page uses start_selected and confirms individual recipients.
            if settings.dry_run:
                raise MessagingRefused(
                    "DRY_RUN está activo para los envíos masivos de la herramienta local.")

            # RAIL 4: type-to-confirm the group code, the way Umbral's `administrar` works.
            # Not an "are you sure" — those are clicked through without reading.
            if (confirm or "").strip().upper() != (course.group_code or "").upper():
                raise MessagingRefused(
                    f"Para enviar de verdad hay que escribir el código del grupo "
                    f"({course.group_code}) tal cual.")
            # RAIL 7: the DB record is the only thing that can notice a repeat.
            if not again:
                dup = store.recent_duplicate(sess, course_id, body)
                if dup is not None:
                    raise MessagingRefused(
                        f"Ese mismo mensaje ya se envió a {course.group_code} el "
                        f"{dup.created_at:%d/%m %H:%M} ({dup.recipient_count} destinatarios). "
                        f"Marca «enviar otra vez» si de verdad quieres repetirlo.")

        job = JobRequest(kind=KIND, status="pending",
                         # See `coursebuild.jobs.create_job` — an unnamed owner is nobody.
                         requested_by=(owner or "").strip().lower(),
                         params_json=json.dumps(
                             {"course_id": course_id, "action": action, "purpose": purpose,
                              "only_me": only_me, "body_preview": body[:120]}))
        sess.add(job)
        sess.commit()
        sess.refresh(job)
        job_id = job.id

    threading.Thread(target=_run,
                     args=(job_id, course_id, action, purpose, body, only_me, again),
                     daemon=True, name=f"messaging-{job_id}").start()
    return job_id
