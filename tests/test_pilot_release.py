"""Beta 0.1 release copy and the request-driven due-work checks (December 13, 2026)."""

import threading

from fastapi.testclient import TestClient

from musai import version
from musai.config import settings
from musai.coursedates import late_windows
from musai.coursedates.late_windows import maybe_check_on_request as real_check


def test_the_about_page_thanks_the_faculty_and_links_linkedin():
    from musai.web.app import app

    page = TestClient(app).get("/about").text
    assert "non-profit project, free for UACH professors" in page
    assert "Faculty of Physical Culture Sciences (FCCF)" in page
    assert 'href="https://www.linkedin.com/in/carlosvilla90"' in page
    assert "messages" not in page.split("About MUS+AI", 2)[-1].split("</article>", 1)[0]


def test_the_footer_names_the_beta():
    from musai.web.app import app

    assert version.LABEL == "Beta 0.1 · Calíope"
    assert version.LABEL in TestClient(app).get("/about").text


def test_the_always_on_loop_is_off_by_default():
    assert settings.background_loop is False


def test_due_work_checks_run_at_most_once_a_minute(monkeypatch):
    started = []
    monkeypatch.setattr(late_windows, "_last_request_check", float("-inf"))
    monkeypatch.setattr(late_windows, "run_due_checks", lambda: started.append(threading.current_thread().name))
    clock = [1000.0]
    monkeypatch.setattr(late_windows.time, "monotonic", lambda: clock[0])

    assert real_check() is True
    clock[0] += 30
    assert real_check() is False
    clock[0] += 31
    assert real_check() is True
    for thread in threading.enumerate():
        if thread.name == "musai-due-checks":
            thread.join(timeout=2)
    assert started == ["musai-due-checks", "musai-due-checks"]


def test_a_check_that_fails_never_raises(monkeypatch):
    from musai.coursedates import scheduled_grading

    def boom():
        raise RuntimeError("database asleep")

    monkeypatch.setattr(scheduled_grading, "tick", boom)
    monkeypatch.setattr(late_windows, "tick", boom)
    late_windows.run_due_checks()


def test_a_signed_in_request_triggers_the_due_work_check(sign_in, monkeypatch):
    """With the minute loop off, the checks ride on signed-in traffic (task 06/09)."""
    from musai.web.app import app

    calls = []
    monkeypatch.setattr(late_windows, "maybe_check_on_request", lambda: calls.append(1) or True)
    TestClient(app).get("/health")
    assert calls == []  # signed out: nothing runs
    sign_in(TestClient(app, follow_redirects=False)).get("/about")
    assert calls == [1]
