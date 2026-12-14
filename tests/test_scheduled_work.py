"""The owner's "Scheduled work" switch (December 13, 2026)."""

import re
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, select

from musai import scheduled_work
from musai.coursedates import late_windows, scheduled_grading
from musai.db import engine
from musai.models import AppSetting, AuditLog, Partial, ScheduledGradingRun
from tests.test_access_review import _unlocked_owner


@pytest.fixture(autouse=True)
def _switch_reset():
    yield
    with Session(engine) as sess:
        row = sess.get(AppSetting, scheduled_work.KEY)
        if row:
            sess.delete(row)
            sess.commit()


def test_it_is_off_until_the_owner_turns_it_on_and_off_means_nothing_runs(monkeypatch):
    calls = []
    monkeypatch.setattr(scheduled_grading, "tick", lambda: calls.append("grading"))
    monkeypatch.setattr(late_windows, "tick", lambda: calls.append("late"))
    assert scheduled_work.enabled() is False
    late_windows.run_due_checks()
    assert calls == []
    with Session(engine) as sess:
        scheduled_work.set_enabled(sess, True, actor="professor@uach.mx")
        sess.commit()
    late_windows.run_due_checks()
    assert calls == ["grading", "late"]


def test_a_run_that_came_due_while_it_was_off_goes_to_review(monkeypatch, my_course):
    professor_id, course_id = my_course
    launched = []
    monkeypatch.setattr(scheduled_grading, "_launch", lambda run_id: launched.append(run_id))
    with Session(engine, expire_on_commit=False) as sess:
        # A real partial: Postgres enforces the foreign key that SQLite lets a placeholder 0 through.
        partial = Partial(course_id=course_id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        sess.add(partial)
        sess.flush()
        run = ScheduledGradingRun(course_id=course_id, partial_id=partial.id, professor_id=professor_id, phase="original",
                                  due_at=datetime.utcnow() - timedelta(hours=3),
                                  original_deadline=datetime.utcnow() - timedelta(hours=3), scope={"activities": []})
        sess.add(run)
        sess.commit()
        scheduled_work.set_enabled(sess, True, actor="professor@uach.mx")
        sess.commit()
    scheduled_grading.tick()
    with Session(engine) as sess:
        assert sess.get(ScheduledGradingRun, run.id).state == "needs_review"
    assert run.id not in launched


def test_the_owner_switches_it_from_the_settings_tab_and_it_is_audited(sign_in, monkeypatch):
    owner, csrf = _unlocked_owner(sign_in, monkeypatch)
    page = owner.get("/admin?tab=settings").text
    assert "Scheduled work" in page and "Turn scheduled work on" in page
    assert owner.post("/admin/settings/scheduled-work", data={"csrf": "forged", "enabled": "on"}).status_code == 403
    assert owner.post("/admin/settings/scheduled-work", data={"csrf": csrf, "enabled": "on"}).status_code == 409
    assert not scheduled_work.enabled()
    done = owner.post("/admin/settings/scheduled-work", data={"csrf": csrf, "enabled": "on", "confirmed": "yes"})
    assert done.status_code == 303 and "done=scheduled_on" in done.headers["location"]
    assert scheduled_work.enabled()
    assert "Turn scheduled work off" in owner.get("/admin?tab=settings").text
    owner.post("/admin/settings/scheduled-work", data={"csrf": csrf, "enabled": "off"})
    assert not scheduled_work.enabled()
    with Session(engine) as sess:
        rows = sess.exec(select(AuditLog).where(AuditLog.action == "settings.scheduled_work")).all()
        assert [r.dry_run for r in rows[-2:]] == [False, False]
