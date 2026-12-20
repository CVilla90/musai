"""The SEGA adapter and writer, end to end in a real browser, against the local SEGA simulator.

`devtools/sega_sim.py` reproduces SEGA's grade capture from its own page code (read on December 20,
2026, with every period closed). These tests drive the real read path and the real save-only writer
through Chromium; nothing reaches the real SEGA. Every test also checks that nothing asked SEGA to
confirm.
"""
import json
from types import SimpleNamespace
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from sqlmodel import Session, select

from devtools.sega_sim import DATES_OVER, ORDINARY_CLOSED, SPECIAL_CLOSED, Sega, running
from musai import jobs
from musai.assistant import course_sega
from musai.automation import sega, sega_writer as W
from musai.config import settings
from musai.db import engine as app_engine
from musai.models import AuditLog, PartialGrade
from tests.test_partials_chat import OWNER, _page, partials  # noqa: F401  (fixture)
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)
from tests.test_sega_chat import TODAY, _check, _save, _send, sega_chat  # noqa: F401  (fixture)

REAL_READ = sega._read_sega
STUDENTS = [("100001", "ALUMNA PRUEBA UNO"), ("100002", "ALUMNO PRUEBA DOS"), ("100003", "ALUMNA PRUEBA TRES")]
PLAN = {"materia": "INGLES I", "sega_group": "1ED-A", "evaluacion": "PARCIAL 1", "group_code": "1-LED-A"}


@pytest.fixture
def sim(monkeypatch):
    fake = Sega.of([("INGLES I", "1ED-A", STUDENTS), ("INGLES II", "2ED-A", [("200001", "ALUMNO PRUEBA")])])
    monkeypatch.setattr(sega, "_shot", lambda *a, **k: None)
    monkeypatch.setattr(W, "_shot", lambda *a, **k: None)
    with running(fake) as url:
        monkeypatch.setattr(settings, "sega_base_url", url)
        yield fake
    assert not fake.confirms, "something asked SEGA to confirm"


def _read(evaluation="PARCIAL 1"):
    return REAL_READ(PLAN | {"evaluacion": evaluation}, "user", "pass", headless=True, with_state=True)


# ── SEGA's own markup ────────────────────────────────────────────────────────

def test_segas_own_closed_page_is_read_and_recognized():
    """SEGA's real page for a closed PARCIAL 1 (students synthetic): grades read, closure recognized."""
    html = (Path(__file__).parent / "data" / "sega_closed_parcial_1.html").read_text(encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.set_content(html)
        assert sega._capture_closed(page) == ORDINARY_CLOSED
        assert {m: r["grade"] for m, r in sega._snapshot(page).items()} == {
            "100001": 9.0, "100002": 8.5, "100003": 7.0}
        assert sega._evaluation_date(page) is None  # SEGA hides its date box once closed
        # Nothing for the writer to fill or click: no visible grade control, no visible save button.
        assert page.locator('select[name="calificacion"]:visible').count() == 0
        with pytest.raises(W.SaveRefused, match="unavailable"):
            W._save_control(page, "PARCIAL 1")
        browser.close()


# ── the read-only path ───────────────────────────────────────────────────────

def test_an_open_evaluation_reads_its_grades_and_a_blank_date(sim):
    sim.evaluation("1ED-A", "PARCIAL 1").grades = {"100001": "9.8"}
    snapshot, state = _read()
    assert snapshot["100001"]["grade"] == 9.8 and snapshot["100002"]["source"] == "select_blank"
    assert set(snapshot) == {"100001", "100002", "100003"}
    # SEGA shows "-" in the date box when the evaluación has no date: that is blank, not unreadable.
    assert state == {"date": "", "closed": None}


def test_closed_evaluations_are_read_and_say_why(sim):
    sim.evaluation("1ED-A", "PARCIAL 2").date = "19/10/2026"
    sim.evaluation("1ED-A", "PARCIAL 2").grades = {"100001": "7.5"}
    sim.close()
    snapshot, state = _read("PARCIAL 2")
    assert snapshot["100001"]["grade"] == 7.5 and state["closed"] == ORDINARY_CLOSED
    assert _read("EXTRAORDINARIO")[1]["closed"] == SPECIAL_CLOSED


def test_dates_over_closes_capture_too(sim):
    sim.evaluation("1ED-A", "PARCIAL 1").dates_over = True
    assert _read()[1]["closed"] == DATES_OVER


# ── the save-only writer ─────────────────────────────────────────────────────

def _operation(**over):
    return dict(course_id=101, partial_id=201, professor_id=91, semester_id=92, group_code="1-LED-A",
                sega_group="1ED-A", evaluacion="PARCIAL 1", sega_date=TODAY, materia="INGLES I", env="prod",
                computed={"100001": 8.4, "100002": 9.1, "100003": 10.0}, skipped_deactivated=[],
                origin="chat") | over


def _write(operation, **kwargs):
    options = dict(actor="test", headless=True, session=None, replacement_baseline=None, preserve_date=False,
                   write_date=True, expected_date="", strict=True)
    return W._save_operation(operation, "user", "pass", **(options | kwargs))


@pytest.fixture
def writer(sim, monkeypatch, engine):
    monkeypatch.setattr(W, "engine", engine)
    return sim, engine


def test_the_writer_saves_once_with_todays_date_and_verifies(writer):
    sim, engine = writer
    with Session(engine) as sess:
        seen = len(sess.exec(select(AuditLog)).all())  # the engine is shared: only this save's rows count
    result = _write(_operation())
    assert result["outcome"] == "saved" and result["date_matches"] and result["save_attempted"]
    assert sim.saves == [{"grupo": "1ED-A", "evaluacion": "PARCIAL 1", "fecha": TODAY,
                          "grades": {"100001": "8.4", "100002": "9.1", "100003": "10.0"}}]
    assert not sim.refused and len(sim.logins) == 2  # one session to save, a fresh one to verify
    with Session(engine) as sess:
        audits = sess.exec(select(AuditLog)).all()[seen:]
    saved = [a for a in audits if a.action.startswith("sega_save")]
    assert [a.action for a in saved] == ["sega_save_verified"], [(a.action, a.target) for a in audits]
    assert json.loads(saved[0].detail_json)["simulator"] and not saved[0].dry_run


def test_the_writer_keeps_segas_date_when_asked(writer):
    sim, engine = writer
    sim.evaluation("1ED-A", "PARCIAL 1").date = "13/09/2026"
    result = _write(_operation(sega_date="13/09/2026"), preserve_date=True, write_date=False, expected_date=None)
    assert result["outcome"] == "saved" and result["date_preserved"]
    assert sim.saves[0]["fecha"] == "13/09/2026"


def _scheduled(operation, **kwargs):
    identity = SimpleNamespace(username="user", password="pass")
    operation = {key: value for key, value in operation.items() if key != "origin"}
    return W.save_scheduled(operation, identity=identity, actor="test", **kwargs)


def test_a_scheduled_save_writes_the_close_date_when_sega_has_none(writer):
    sim, _ = writer
    result = _scheduled(_operation(sega_date="13/09/2026"))
    assert result["outcome"] == "saved" and result["date_matches"] and result["date"] == "13/09/2026"
    assert sim.saves[0]["fecha"] == "13/09/2026"


def test_a_scheduled_save_keeps_the_date_sega_already_has(writer):
    """The owner, December 20, 2026: the same rule as the chat's save. SEGA's date stays when it has one."""
    sim, _ = writer
    sim.evaluation("1ED-A", "PARCIAL 1").date = "15/09/2026"
    result = _scheduled(_operation(sega_date="13/09/2026"))
    assert result["outcome"] == "saved" and result["date_preserved"] and result["date"] == "15/09/2026"
    assert result["date_matches"] is None and sim.saves[0]["fecha"] == "15/09/2026"


def test_a_scheduled_late_run_raises_grades_and_keeps_segas_date(writer):
    sim, _ = writer
    evaluation = sim.evaluation("1ED-A", "PARCIAL 1")
    evaluation.date, evaluation.grades = "15/09/2026", {"100001": "8.4", "100002": "9.1", "100003": "9.0"}
    baseline = {"100001": 8.4, "100002": 9.1, "100003": 9.0}
    result = _scheduled(_operation(sega_date="13/09/2026"), replacement_baseline=baseline)
    assert result["outcome"] == "saved" and result["date_preserved"]
    assert sim.saves[0]["fecha"] == "15/09/2026" and sim.saves[0]["grades"]["100003"] == "10.0"


def test_the_writer_refuses_a_closed_evaluation_with_segas_words(writer):
    sim, engine = writer
    sim.close("PARCIAL 1")
    with pytest.raises(W.SaveRefused, match="SEGA is closed for this evaluación. Ya se ha realizado el cierre"):
        _write(_operation())
    assert not sim.saves and not sim.refused


def test_the_writer_never_overwrites_a_different_grade(writer):
    sim, engine = writer
    sim.evaluation("1ED-A", "PARCIAL 1").grades = {"100002": "5.0"}
    with pytest.raises(W.SaveRefused, match="different grade"):
        _write(_operation())
    assert not sim.saves


def test_the_writer_refuses_a_date_that_moved_since_the_check(writer):
    sim, engine = writer
    sim.evaluation("1ED-A", "PARCIAL 1").date = "01/12/2026"
    with pytest.raises(W.SaveRefused, match="date changed since the check"):
        _write(_operation())  # the check saw no date
    assert not sim.saves


def test_the_writer_refuses_a_roster_that_differs(writer):
    sim, engine = writer
    with pytest.raises(W.SaveRefused, match="roster differs"):
        _write(_operation(computed={"100001": 8.4, "100002": 9.1}))
    assert not sim.saves


# ── the chat, end to end ─────────────────────────────────────────────────────

def _job(kind, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = jobs.recent(owner=OWNER, kind=kind)
        if found and found[0]["status"] in ("done", "failed"):
            return found[0]
        time.sleep(0.1)
    pytest.fail(f"The {kind} job did not finish.")


def _simulated_for(course_id, period):
    """A simulator holding the course's roster, with the group and subject MUS+AI will look for."""
    from musai.models import Course, Partial

    with Session(app_engine) as sess:
        plan = sega.dry_run_plan(sess, sess.get(Course, course_id), sess.get(Partial, period))
    return Sega.of([(plan["materia"], plan["sega_group"], [(m, "ALUMNO PRUEBA") for m in plan["computed"]])]), plan


def test_the_chat_checks_and_saves_through_the_simulated_sega(sega_chat, sim, monkeypatch):  # noqa: F811
    client, course_id, period, ana, answers, read, reads = sega_chat
    monkeypatch.setattr(sega, "_read_sega", REAL_READ)
    monkeypatch.setattr(course_sega, "today", lambda: TODAY)
    _page(client, course_id, period, "compute")
    fake, plan = _simulated_for(course_id, period)
    with running(fake) as url:
        monkeypatch.setattr(settings, "sega_base_url", url)
        job = _send(client, course_id, period, answers)
        assert _check(client, course_id, job["id"]).status_code == 200
        check = _job(course_sega.CHECK_KIND)
        assert check["result"]["ready"] and check["result"]["date"] == "" and not check["result"]["closed"]
        shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/check/{check['id']}").text
        assert "data-sega-confirm" in shown and 'data-sega-date="new"' in shown

        typed = course_sega.phrase(job["result"]["sega"], "en")
        assert _save(client, course_id, job["id"], typed, TODAY).status_code == 200
        save = _job(course_sega.SAVE_KIND)
    assert save["status"] == "done" and save["result"]["ok"] and save["result"]["outcome"] == "saved"
    assert fake.saves == [{"grupo": plan["sega_group"], "evaluacion": "PARCIAL 1", "fecha": TODAY,
                           "grades": {m: f"{v:.1f}" for m, v in plan["computed"].items()}}]
    assert not fake.confirms and not fake.refused
    with Session(app_engine) as sess:
        rows = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period)).all()
    assert {row.sega_status for row in rows} == {"saved"}


def test_the_chat_says_sega_is_closed_and_offers_no_save(sega_chat, sim, monkeypatch):  # noqa: F811
    client, course_id, period, ana, answers, read, reads = sega_chat
    monkeypatch.setattr(sega, "_read_sega", REAL_READ)
    _page(client, course_id, period, "compute")
    fake, plan = _simulated_for(course_id, period)
    fake.close()
    with running(fake) as url:
        monkeypatch.setattr(settings, "sega_base_url", url)
        job = _send(client, course_id, period, answers)
        _check(client, course_id, job["id"])
        check = _job(course_sega.CHECK_KIND)
        shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/check/{check['id']}").text
    assert check["result"]["closed"] and check["result"]["notice"] == ORDINARY_CLOSED
    assert "data-sega-closed" in shown and "data-sega-confirm" not in shown
    assert not fake.saves and not fake.confirms
