"""Background browser jobs, owned by the professor who started them.

**This module is the honest answer to "nothing in this app should take more than a minute."**
It cannot make Moodle faster — a restore is a queued PHP job on UACH's server and takes what it
takes (COURSE_EDITING §7: ~15 minutes for a 50 MB archive). What it can do is make sure *the
professor* never waits on it: the POST returns in well under a second with a job id, the browser
work happens on a worker thread, and the page renders the real steps as they arrive. She can
start all her restores, close the tab, and come back.

Generalised from `musai/coursebuild/jobs.py`, which proved the shape on publish jobs and is
hard-wired to one kind. The differences here are the two that multi-professor forces:

* 🔴 **Every job has an owner and `get()` refuses to answer about anyone else's.** Job ids are
  small integers; without the ownership check, `/jobs/41` is an enumerable window into a
  colleague's course names and error messages.
* **The worker resolves its own DB objects.** Passing an ORM instance across a thread boundary
  hands the worker a row bound to a session that is already closed.

⚠️ Threads, not processes, because the cockpit and the local runner are the same process on
The owner's machine today (PLAN §2). The `JobRequest` row is already the handoff point for the day
they split.
"""

from __future__ import annotations

import json
import threading
import traceback
from contextlib import contextmanager
from datetime import datetime
from typing import Callable, Optional

from sqlmodel import Session, select

from musai import observability
from musai.automation._log import describe_exception, logger as log
from musai.config import settings
from musai.db import engine
from musai.models import JobRequest
from musai.semesters import campus_time

MAP_COURSES = "map_courses"
COURSE_BACKUP = "course_backup"
COURSE_RESTORE = "course_restore"
CREDENTIAL_CHECK = "credential_check"
ACTIVITY_INVENTORY = "activity_inventory"
ACTIVITY_ZERO_DRYRUN = "activity_zero_dryrun"
ACTIVITY_ZERO_APPLY = "activity_zero_apply"

TERMINAL = ("done", "failed")

#: A job older than this that no thread here is running is presumed dead — the process was restarted
#: mid-run, which on a laptop that sleeps is the normal way a job ends. Reported as "unknown",
#: never as "failed": a restore whose worker vanished may well have completed on Moodle's side,
#: and `feedback_timeout_is_not_failure` was paid for by exactly that inference.
STALE_AFTER_S = 3600


# Jobs run as threads of this process (PLAN §2), so a restart ends them without a word. A job
# still marked pending or running that is not alive here, and has not progressed since this
# process started (or for INTERRUPTED_AFTER_S), was cut off: it can be reviewed or resumed, never
# silently retried. Exact for one instance; the pilot must run a single instance (task 15).
_alive: set[int] = set()
_alive_lock = threading.Lock()
_PROCESS_STARTED = datetime.utcnow()
INTERRUPTED_AFTER_S = 15 * 60


def is_alive(job_id: int) -> bool:
    with _alive_lock:
        return job_id in _alive


def any_alive() -> bool:
    """True while this process is running a job, whoever started it."""
    with _alive_lock:
        return bool(_alive)


def interrupted(job: dict) -> bool:
    """True for a job a restart (or a crash) cut off. See the comment above `_alive`."""
    if job.get("status") not in ("pending", "running") or is_alive(job["id"]):
        return False
    stamp = (job.get("result") or {}).get("last_progress_at")
    try:
        last = datetime.fromisoformat(str(stamp).rstrip("Z")) if stamp else job.get("created_at")
    except ValueError:
        last = job.get("created_at")
    if not isinstance(last, datetime):
        return False
    return last < _PROCESS_STARTED or (_now() - last).total_seconds() > INTERRUPTED_AFTER_S


def _now() -> datetime:
    return datetime.utcnow()


def create(kind: str, *, owner: str, params: Optional[dict] = None) -> int:
    with Session(engine) as sess:
        job = JobRequest(kind=kind, requested_by=owner, status="pending",
                         params_json=json.dumps(params or {}, default=str))
        sess.add(job)
        sess.commit()
        sess.refresh(job)
        return job.id


def update(job_id: int, *, bind=None, **fields) -> None:
    """Append a step and/or merge result fields. Safe to call from the worker thread."""
    with Session(bind if bind is not None else engine) as sess:
        job = sess.get(JobRequest, job_id)
        if not job:
            return
        # A paused build ends as `failed` so it can be continued, but nothing went wrong.
        failed = (fields.get("status") == "failed" and job.status != "failed"
                  and not (fields.get("result") or {}).get("paused"))
        kind = job.kind
        result = json.loads(job.result_json or "{}")
        now = _now()
        steps = result.get("steps", [])
        if "step" in fields:
            steps.append({"t": campus_time(now).strftime("%H:%M:%S"), "msg": fields.pop("step")})
        result["steps"] = steps
        if "event" in fields:
            result.setdefault("events", []).append({"at": now.isoformat(timespec="seconds") + "Z",
                                                    **fields.pop("event")})
        result.update(fields.pop("result", {}))
        result["last_progress_at"] = now.isoformat(timespec="seconds") + "Z"
        if fields.get("status") == "running" or "release" not in result:
            result["release"] = observability.identifier(settings.diagnostics_release, "unlabeled")
            if observability.current_request_id():
                result["request_id"] = observability.current_request_id()
        job.result_json = json.dumps(result, default=str)
        for k, v in fields.items():
            setattr(job, k, v)
        sess.add(job)
        sess.commit()
    if failed:
        observability.job_failed(job_id, kind)


def _shape(job: JobRequest) -> dict:
    result = json.loads(job.result_json or "{}")
    running = job.status not in TERMINAL
    age = (_now() - (job.created_at or _now())).total_seconds()
    shaped = {
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "owner": job.requested_by,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
        "result": result,
        "params": json.loads(job.params_json or "{}"),
        "running": running,
        "age_s": int(age),
    }
    # Distinguished from `failed` on purpose — see STALE_AFTER_S. A job this process is running is never stale,
    # however long it takes: a restore of over an hour counted as dead, and a second one could start on top of it
    # (found in review, December 22, 2026).
    shaped["stale"] = running and age > STALE_AFTER_S and not is_alive(job.id)
    return shaped


def as_dict(job: JobRequest) -> dict:
    """A `JobRequest` row in the shape every other job reader returns."""
    return _shape(job)


def get(job_id: int, *, owner: str) -> Optional[dict]:
    """One job, **only if `owner` started it**. `None` covers both "no such job" and "not yours".

    Collapsing those two into one answer is deliberate: a distinguishable "not yours" confirms
    the job exists, and job ids are sequential.
    """
    with Session(engine) as sess:
        job = sess.get(JobRequest, job_id)
        if job is None or job.requested_by != owner:
            return None
        return _shape(job)


def recent(*, owner: str, kind: Optional[str] = None, limit: int = 10) -> list[dict]:
    with Session(engine) as sess:
        stmt = select(JobRequest).where(JobRequest.requested_by == owner)
        if kind:
            stmt = stmt.where(JobRequest.kind == kind)
        rows = sess.exec(stmt.order_by(JobRequest.id.desc()).limit(limit)).all()
        return [_shape(r) for r in rows]


def running_for(owner: str, kind: str, *, target: Optional[str] = None) -> Optional[dict]:
    """A job of this kind already in flight for this professor, if any.

    🔴 The guard against the double-click that starts two restores into the same course. The
    second one would wipe what the first had just written, halfway through writing it — and
    `restore.py`'s own post-restore count is unreliable enough that neither run would report it
    honestly. A stale job does not block: it is presumed dead, so a genuinely stuck row can
    never lock a professor out of their own course forever.
    """
    for job in recent(owner=owner, kind=kind, limit=25):
        # A job a restart cut off is not in flight either: no thread will ever finish it, and
        # counting it would send every new request back to it until it turns stale (an hour).
        if not job["running"] or job["stale"] or interrupted(job):
            continue
        if target is None or str(job["params"].get("target")) == str(target):
            return job
    return None


def has_live_job(owner: str) -> bool:
    """True while one of this professor's jobs is still in flight, from any job store.

    Course, publishing and messaging jobs all keep their row here, so one look covers every
    progress page. Stale and cut-off jobs do not count: nothing is working on them.
    """
    return any(job["running"] and not job["stale"] and not interrupted(job)
               for job in recent(owner=owner, limit=10))


#: One change at a time in each Moodle course: `{course id: job id}`. A restore empties the course while another
#: job may be building in it, and two of them would each report what the other undid.
_writing: dict[int, int] = {}
COURSE_BUSY = "Another change is being made in this course now. Try again when it finishes."


def course_busy(course_id: int, *, but: int | None = None) -> bool:
    """True while a job of this process is changing this course in Moodle (`but` is the job that asks)."""
    with _alive_lock:
        return _writing.get(int(course_id), but) != but


def _claim(course_id: int | None, job_id: int) -> bool:
    with _alive_lock:
        if course_id is None:
            return True
        return _writing.setdefault(int(course_id), job_id) == job_id


def _release(course_id: int | None, job_id: int) -> None:
    with _alive_lock:
        if course_id is not None and _writing.get(int(course_id)) == job_id:
            del _writing[int(course_id)]


@contextmanager
def writing(course_id: int, holder: int):
    """For the few that change a course outside `launch`. Yields False when another change is under way."""
    mine = _claim(course_id, holder)
    try:
        yield mine
    finally:
        if mine:
            _release(course_id, holder)


def start(kind: str, *, owner: str, params: Optional[dict] = None,
          work: Callable[[int], dict], writes: Optional[int] = None) -> int:
    """Create the row, run `work(job_id)` on a worker thread, return the id immediately.

    `work` receives the job id so it can report steps, and returns the result dict. Its `ok`
    key decides `done` vs `failed`; a `work` that returns no `ok` is treated as failed rather
    than as success, because "the function returned" is not evidence that Moodle did anything.
    `writes` is the MUS+AI id of the course this job changes in Moodle (`course_busy`).
    """
    job_id = create(kind, owner=owner, params=params)
    launch(job_id, kind, owner=owner, params=params, work=work, writes=writes)
    return job_id


def launch(job_id: int, kind: str, *, owner: str, params: Optional[dict] = None,
           work: Callable[[int], dict], writes: Optional[int] = None) -> None:
    """Run an existing job after its caller has reserved it in the database.

    With `writes`, nothing starts while another job changes that course: this one ends at once, refused.
    The pages look at `course_busy` first; this is the check that can't be raced.
    """
    request_id = observability.current_request_id()
    if not _claim(writes, job_id):
        update(job_id, status="failed", finished_at=_now(),
               result={"ok": False, "refused": True, "error": COURSE_BUSY})
        return

    def runner() -> None:
        import time

        from musai import metering

        update(job_id, status="running")
        t0 = time.monotonic()

        def bill() -> None:
            """Book the wall-clock this job held a container for.

            🔴 Billed in `finally`, so a job that fails at minute fourteen still costs what it
            cost. A ledger that only records successes understates precisely the runs worth
            looking at, and "my restore died and I still got charged" is the truth — the
            machine ran either way.

            ⚠️ Wall-clock, not CPU time: Autoscale bills the machine you configured for as long
            as it is serving, and most of a restore is this thread waiting on a queued PHP job
            on UACH's server. `record_safely` swallows its own failures — an accounting error
            must never surface to the professor as a failed course write.
            """
            metering.record_safely(owner, kind, seconds=time.monotonic() - t0,
                                   detail=str((params or {}).get("target", ""))[:60])

        try:
            try:
                result = work(job_id) or {}
            finally:
                _release(writes, job_id)  # before the row says "done", so the next change finds the course free
            update(job_id,
                   status="done" if result.get("ok") else "failed",
                   finished_at=_now(),
                   result={k: v for k, v in result.items() if k != "steps"})
        except Exception as e:
            # This thread is the end of the line — nothing above it will ever print a
            # traceback, so it is logged here AND kept on the row. `describe_exception`
            # because a bare `{e}` once turned a NotImplementedError into the message "ERROR: ".
            message = describe_exception(e)
            tb = traceback.format_exc()
            log.error(f"{kind} job {job_id} failed: {message}\n{tb}")
            update(job_id, status="failed", finished_at=_now(), step=f"ERROR: {message}",
                   result={"ok": False, "error": message, "traceback": tb,
                           "diagnostics_error_code": type(e).__name__})
        finally:
            bill()

    def traced_runner():
        from musai import audit

        try:
            with observability.trace_scope(request_id=request_id, job_id=job_id), audit.acting_as(owner):
                runner()
        finally:
            with _alive_lock:
                _alive.discard(job_id)

    with _alive_lock:
        _alive.add(job_id)

    threading.Thread(target=traced_runner, daemon=True, name=f"{kind}-{job_id}").start()
