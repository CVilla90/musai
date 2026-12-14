"""One recovery view inside Grades; opening a page never recomputes recorded grades."""
import json
import hmac
import logging
from datetime import datetime, timezone
from time import monotonic

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session, select

from musai import jobs
from musai.db import engine
from musai.config import settings
from musai.grading import recovery_simulation as simulation
from musai.models import RecoveryWindow
from musai.moodle_spaces import CAPACITACION, course_host, development_access
from musai.web.deps import owned_course

router = APIRouter()
_log = logging.getLogger("uvicorn.error")


def simulation_available(professor, course):
    return (development_access(professor) and course.moodle_env == "staging" and course_host(course) == CAPACITACION
            and course.group_code == simulation.PILOT_GROUP and str(course.moodle_course_id) == simulation.PILOT_MOODLE_ID)


def _simulation_course(request, sess, course_id):
    professor, course = owned_course(request, sess, course_id, allow_catalog=True)
    if not simulation_available(professor, course):
        raise HTTPException(404, "Recovery simulation is unavailable for this course.")
    return professor, course


def _simulation_token(professor_id, course_id):
    return hmac.digest(settings.session_secret.encode(),
                       f"recovery-simulation:{professor_id}:{course_id}".encode(), "sha256").hex()


def record_simulation(professor, course):
    """Persist only a simulated job receipt. The course models are never changed."""
    if not simulation_available(professor, course) or course.professor_id != professor.id:
        raise ValueError("Recovery simulation is unavailable for this course.")
    job_id = jobs.create(simulation.JOB_KIND, owner=professor.email,
                         params={"target": course.id, "host": CAPACITACION, "simulation": True})
    jobs.update(job_id, status="running")
    started = monotonic()
    try:
        result = simulation.run()
    except Exception:
        _log.exception("Recovery simulation failed for request %s", job_id)
        result = {"ok": False, "simulation": True, "events": [
            {"event": "simulation_failed", "phase": "simulation", "outcome": "error"}]}
    now = datetime.now(timezone.utc)
    for event in result["events"]:
        event.update(at=now.isoformat(timespec="seconds"), job_id=job_id, course_id=course.id)
        _log.info("Recovery simulation %s", json.dumps(event, sort_keys=True))
    result["duration_ms"] = round(1000 * (monotonic() - started), 2)
    jobs.update(job_id, status="done" if result["ok"] else "failed", finished_at=now.replace(tzinfo=None), result=result)
    return job_id


@router.get("/courses/{course_id}/recovery/simulation", response_class=HTMLResponse)
def simulation_view(request: Request, course_id: int, run: int | None = None):
    from musai.web.app import templates

    with Session(engine, expire_on_commit=False) as sess:
        professor, course = _simulation_course(request, sess, course_id)
        if run is not None:
            job = jobs.get(run, owner=professor.email)
            if not job or job["kind"] != simulation.JOB_KIND or job["params"].get("target") != course.id:
                raise HTTPException(404, "No such recovery simulation.")
        else:
            job = next((item for item in jobs.recent(owner=professor.email, kind=simulation.JOB_KIND)
                        if item["params"].get("target") == course.id), None)
    return templates.TemplateResponse(request, "recovery_simulation.html", {
        "request": request, "course": course, "job": job,
        "csrf": _simulation_token(professor.id, course.id),
    })


@router.post("/courses/{course_id}/recovery/simulation", response_class=RedirectResponse)
def start_simulation(request: Request, course_id: int, csrf: str = Form(...)):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = _simulation_course(request, sess, course_id)
        if not hmac.compare_digest(csrf, _simulation_token(professor.id, course.id)):
            raise HTTPException(403, "Reload the simulation page and try again.")
    job_id = record_simulation(professor, course)
    return RedirectResponse(f"/courses/{course_id}/recovery/simulation?run={job_id}", status_code=303)


@router.get("/courses/{course_id}/recovery", response_class=HTMLResponse)
def recovery_view(request: Request, course_id: int):
    from musai.web.app import templates
    with Session(engine, expire_on_commit=False) as sess:
        _, course = owned_course(request, sess, course_id)
        windows = sess.exec(select(RecoveryWindow).where(RecoveryWindow.course_id == course.id)).all()
        cards = []
        for window in windows:
            baseline = json.loads(window.baseline_json)
            inspection = json.loads(window.inspection_json)
            proposal = json.loads(window.proposal_json)
            close = inspection.get("closes_at")
            status = window.status
            if status == "open" and close and datetime.fromisoformat(close) < datetime.now(timezone.utc):
                status = "awaiting_grading"
            proposed = {r["student_id"]: r for r in proposal.get("totals", [])}
            recorded = {r["student_id"]: r for r in baseline["partial_grades"]}
            rows = [{"student": s, "recorded": recorded[s["id"]]["recorded_value"],
                     "proposal": proposed.get(s["id"])} for s in baseline["students"]]
            cards.append({"window": window, "baseline": baseline, "inspection": inspection,
                          "proposal": proposal, "status": status,
                          "close": close, "rows": sorted(rows, key=lambda r: r["student"]["full_name"])})
    return templates.TemplateResponse(request, "course_recovery.html", {
        "request": request, "course": course, "cards": cards})
