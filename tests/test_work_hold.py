"""While a job runs, the page keeps one long request open so Replit Autoscale keeps the CPU on.

See `hold_while_working` in `musai/web/routes_transfer.py` and the second script in `base.html`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from musai import jobs
from musai.web import routes_transfer

TEMPLATES = Path(__file__).resolve().parent.parent / "musai" / "web" / "templates"
EMAIL = "hold.tester@uach.mx"


@pytest.fixture
def client(sign_in):
    from musai.web.app import app

    return sign_in(TestClient(app, follow_redirects=False), email=EMAIL)


@pytest.fixture
def quick_holds(monkeypatch):
    monkeypatch.setattr(routes_transfer, "HOLD_SECONDS", 0)
    monkeypatch.setattr(routes_transfer, "HOLD_CHECK_SECONDS", 0)


def _finish_all(owner: str) -> None:
    for job in jobs.recent(owner=owner, limit=50):
        if job["running"]:
            jobs.update(job["id"], status="done")


def test_a_job_in_flight_counts_until_it_finishes():
    owner = "live.job@uach.mx"
    _finish_all(owner)
    assert not jobs.has_live_job(owner)
    job_id = jobs.create(jobs.CREDENTIAL_CHECK, owner=owner)
    assert jobs.has_live_job(owner)
    jobs.update(job_id, status="done")
    assert not jobs.has_live_job(owner)


def test_the_hold_answers_at_once_when_nothing_is_running(client, quick_holds):
    _finish_all(EMAIL)
    r = client.get("/work-hold")
    assert r.status_code == 200
    assert r.json() == {"running": False}
    assert r.headers["cache-control"] == "no-store"


def test_the_hold_reports_a_running_job(client, quick_holds):
    _finish_all(EMAIL)
    job_id = jobs.create(jobs.CREDENTIAL_CHECK, owner=EMAIL)
    try:
        assert client.get("/work-hold").json() == {"running": True}
    finally:
        jobs.update(job_id, status="done")


def test_another_professors_job_does_not_hold_my_request(client, quick_holds):
    _finish_all(EMAIL)
    job_id = jobs.create(jobs.CREDENTIAL_CHECK, owner="someone.else@uach.mx")
    try:
        assert client.get("/work-hold").json() == {"running": False}
    finally:
        jobs.update(job_id, status="done")


def test_a_signed_out_hold_is_refused():
    from musai.web.app import app

    r = TestClient(app, follow_redirects=False).get("/work-hold")
    assert r.status_code in (303, 401)


def _polling_triggers() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted(TEMPLATES.glob("*.html")):
        for value in re.findall(r'hx-trigger="([^"]*)"', path.read_text(encoding="utf-8")):
            if "every" in value or "delay" in value:
                found.setdefault(path.name, []).append(value)
    return found


def test_every_progress_poll_is_one_the_hold_script_recognises():
    """`base.html` decides "a job is running here" from these attribute prefixes."""
    for name, values in _polling_triggers().items():
        for value in values:
            assert value.startswith("every ") or "delay:" in value, f"{name}: {value}"


def test_only_progress_cards_poll():
    """A poll that never stops would keep a hold open, and the server awake, for as long as the
    tab is open. Each of these renders its trigger only while its job is running; a new one has
    to do the same before it joins this list."""
    assert set(_polling_triggers()) == {
        "content_missing_work_result.html", "content_restore_status.html", "content_sega_check.html", "content_student_dates_result.html", "content_sega_save.html", "course_dates_progress.html", "course_dates_read.html",
        "desktop_check.html", "grader_inventory.html", "grader_run.html",
        "grader_zero_job.html", "grading_status_progress.html", "job_progress.html",
        "message_progress.html", "special_exams.html", "syllabus_status.html",
        "work_progress.html",
    }


def test_the_page_script_holds_and_warns():
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert '"/work-hold"' in base and "beforeunload" in base and 'id="keep-open"' in base


def test_the_hold_waits_while_the_job_runs_and_ends_when_it_finishes(client, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(routes_transfer, "HOLD_SECONDS", 10)
    monkeypatch.setattr(routes_transfer, "HOLD_CHECK_SECONDS", 0.1)
    _finish_all(EMAIL)
    job_id = jobs.create(jobs.CREDENTIAL_CHECK, owner=EMAIL)
    threading.Timer(0.8, lambda: jobs.update(job_id, status="done")).start()
    started = time.monotonic()
    r = client.get("/work-hold")
    elapsed = time.monotonic() - started
    assert r.json() == {"running": False}
    assert 0.7 <= elapsed < 5, elapsed


def test_slow_answers_are_logged_by_route_but_the_hold_is_not(caplog):
    from types import SimpleNamespace

    from starlette.requests import Request

    from musai.web.app import _log_if_slow

    def request(path: str) -> Request:
        return Request({"type": "http", "method": "GET", "path": "/x", "headers": [],
                        "route": SimpleNamespace(path=path)})

    with caplog.at_level("WARNING", logger="uvicorn.error"):
        _log_if_slow(request("/work/{job_id}"), 23.4)
        _log_if_slow(request("/work-hold"), 25.0)
        _log_if_slow(request("/settings"), 0.2)
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["Slow response: GET /work/{job_id} took 23.4 s"]
