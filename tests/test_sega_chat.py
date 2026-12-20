"""SEGA from the Course Assistant chat (task 23, step 5B): review, a read-only check, then the save.

SEGA's browser read is faked at `sega._read_sega` and the writer's browser session at
`sega_writer._save_operation`; everything around them (the plan, the seals, the refusals of changed
grades, the recorded dry-run status, the date rule) is the real code. Nothing here can reach SEGA.
"""
import time

import pytest
from sqlmodel import Session, select

from musai import jobs
from musai.assistant import course_reader, course_sega
from musai.automation import credentials, sega
from musai.db import engine
from musai.models import PartialGrade
from tests.test_partials_chat import OWNER, _ask, _page, _professor_id, partials  # noqa: F401  (fixture)
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)
from musai.web import routes_content


class _Login:
    username, password = "synthetic-user", "synthetic-pass"


@pytest.fixture
def sega_chat(partials, monkeypatch):  # noqa: F811
    client, course_id, period, ana, answers = partials
    monkeypatch.setattr(credentials, "resolve_for_professor", lambda professor, system="moodle": _Login())
    reads = []

    def read(plan, user, pwd, *, headless, with_state=False):
        reads.append((plan["sega_group"], plan["evaluacion"], user))
        if read.during:
            read.during()
        rows = {mat: dict(read.rows.get(mat, {"grade": None, "source": "select_blank"})) for mat in plan["computed"]}
        return (rows, {"date": read.date, "closed": read.closed}) if with_state else rows

    read.rows, read.date, read.during, read.closed = {}, "", None, None
    monkeypatch.setattr(sega, "_read_sega", read)
    return client, course_id, period, ana, answers, read, reads


def _send(client, course_id, period, answers):
    return _ask(client, course_id, "Send Partial 1 to SEGA", answers, {"intent": "sega", "period": str(period)})


def _check(client, course_id, job_id, **headers):
    return client.post(f"/courses/{course_id}/content-assistant/{job_id}/sega/check",
                       data={"csrf": routes_content._csrf(_professor_id(course_id), course_id)}, headers=headers)


def _finished(course_id, job_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        check = jobs.recent(owner=OWNER, kind=course_sega.CHECK_KIND)[0]
        if check["status"] in ("done", "failed"):
            return check
        time.sleep(0.02)
    pytest.fail("The SEGA check did not finish.")


def test_sega_requests_reach_the_router():
    assert course_reader.needs_router("Send Parcial 2 to SEGA")
    assert course_reader.needs_router("Sube el parcial 1 a SEGA")


def test_grades_not_recomputed_are_not_offered_to_sega(sega_chat):
    client, course_id, period, ana, answers, read, reads = sega_chat
    job = _send(client, course_id, period, answers)
    text = job["result"]["answer"]["text"]
    assert "Before this can go to SEGA:" in text and "Recompute Partial 1" in text
    assert not job["result"].get("sega") and not reads


def test_the_check_reads_sega_once_and_records_it(sega_chat):
    client, course_id, period, ana, answers, read, reads = sega_chat
    _page(client, course_id, period, "compute")
    job = _send(client, course_id, period, answers)
    card = job["result"]["sega"]
    assert card["count"] == 2 and card["approval"] and card["evaluation"] == "PARCIAL 1"
    assert "2 grades would go to SEGA:" in job["result"]["answer"]["text"] and not reads
    assert "data-sega-check" in client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text

    started = _check(client, course_id, job["id"], **{"HX-Request": "true"})
    assert started.status_code == 200 and "data-sega-check-result" in started.text
    check = _finished(course_id, job["id"])
    assert check["result"]["ok"] and check["result"]["ready"] and check["result"]["diff"]["blank"] == 2
    assert reads == [("WEIGHTS-TEST", "PARCIAL 1", "synthetic-user")]
    shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/check/{check['id']}").text
    assert "data-sega-ready" in shown and "hx-trigger" not in shown  # done: no more polling
    with Session(engine) as sess:
        assert {row.sega_status for row in sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period))} \
            == {"dry_run_ok"}
    # The card now loads its check instead of offering a second one.
    assert _check(client, course_id, job["id"]).status_code == 200 and len(reads) == 1


def test_a_different_grade_in_sega_is_never_offered_for_saving(sega_chat):
    client, course_id, period, ana, answers, read, reads = sega_chat
    _page(client, course_id, period, "compute")
    read.rows = {ana.matricula: {"grade": 3.0, "source": "select"}}
    job = _send(client, course_id, period, answers)
    _check(client, course_id, job["id"])
    check = _finished(course_id, job["id"])
    assert check["result"]["diff"]["differs"] == 1 and not check["result"]["ready"]
    shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/check/{check['id']}").text
    assert "data-sega-blocked" in shown


def test_grades_changed_after_the_review_are_refused_before_sega_opens(sega_chat):
    client, course_id, period, ana, answers, read, reads = sega_chat
    _page(client, course_id, period, "compute")
    job = _send(client, course_id, period, answers)
    _page(client, course_id, period, "override", student_id=ana.id, final="9.9")
    assert _check(client, course_id, job["id"]).status_code == 409 and not reads


def test_a_tampered_card_or_a_missing_login_starts_nothing(sega_chat, monkeypatch):
    client, course_id, period, ana, answers, read, reads = sega_chat
    _page(client, course_id, period, "compute")
    job = _send(client, course_id, period, answers)
    card = job["result"]["sega"]
    jobs.update(job["id"], result={"sega": {**card, "values": {**card["values"], ana.matricula: 10.0}}})
    assert _check(client, course_id, job["id"]).status_code == 409 and not reads

    def missing(professor, system="moodle"):
        raise credentials.CredentialsMissing("no login")

    monkeypatch.setattr(credentials, "resolve_for_professor", missing)
    job = _send(client, course_id, period, answers)
    assert "Save your SEGA login in Settings first." in job["result"]["answer"]["text"]
    assert not job["result"].get("sega")


def test_the_by_course_dry_run_refuses_a_changed_plan(sega_chat):
    client, course_id, period, ana, answers, read, reads = sega_chat
    _page(client, course_id, period, "compute")
    with pytest.raises(RuntimeError, match="changed since the review"):
        sega.dry_run_for_course(course_id, period, user="u", password="p", expected={"nobody": 1.0})
    assert not reads


# ── Codex's findings on 5B-1 (December 20) ─────────────────────────────────────

def _set_evaluation(period, label):
    from musai.models import Partial

    with Session(engine) as sess:
        sess.get(Partial, period).sega_evaluacion = label
        sess.commit()


def _set_grade(period, student_id, extra, status="none"):
    """Changes the uploading value as extra credit would, behind the chat's back."""
    with Session(engine) as sess:
        row = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period,
                                                   PartialGrade.student_id == student_id)).one()
        row.extra_points, row.sega_status = extra, status
        sess.add(row)
        sess.commit()


def test_a_changed_evaluation_is_refused_before_sega_opens(sega_chat):
    client, course_id, period, ana, answers, read, reads = sega_chat
    _page(client, course_id, period, "compute")
    job = _send(client, course_id, period, answers)
    assert job["result"]["sega"]["evaluation"] == "PARCIAL 1"
    _set_evaluation(period, "PARCIAL 2")
    refused = _check(client, course_id, job["id"])
    assert refused.status_code == 409 and "group or evaluation changed" in refused.text and not reads
    # The worker checks again, in case it changes between the button and the read.
    with pytest.raises(RuntimeError, match="group or evaluation changed"):
        sega.dry_run_for_course(course_id, period, user="u", password="p", evaluation="PARCIAL 1")
    assert not reads


def test_a_grade_changed_while_sega_is_read_is_not_recorded(sega_chat):
    client, course_id, period, ana, answers, read, reads = sega_chat
    _page(client, course_id, period, "compute")
    job = _send(client, course_id, period, answers)
    read.during = lambda: _set_grade(period, ana.id, 2.0)
    _check(client, course_id, job["id"])
    check = _finished(course_id, job["id"])
    assert not check["result"]["ok"] and check["result"]["error"] == sega.CHANGED and reads
    with Session(engine) as sess:
        statuses = {row.sega_status for row in sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period))}
    assert "dry_run_ok" not in statuses


# ── 5B-2: the save (Guardar only), with the date rule ─────────────────────────

TODAY = "20/12/2026"


@pytest.fixture
def sega_save(sega_chat, monkeypatch):
    """The writer's browser session is faked; chat_operation, the seals and the date rule are real."""
    from musai.automation import sega_writer

    monkeypatch.setattr(course_sega, "today", lambda: TODAY)
    saves = []

    def save_operation(operation, user, password, **kwargs):
        saves.append({"operation": operation, "user": user, **kwargs})
        if save_operation.before:
            save_operation.before()
        if kwargs.get("before_save"):
            kwargs["before_save"]()
        return {"ok": True, "outcome": save_operation.outcome, "save_attempted": True, "skipped_deactivated": 0,
                "verification": {"matches": len(operation["computed"]), "total": len(operation["computed"]),
                                 "complete": save_operation.outcome == "saved"},
                "date_matches": True, "date_preserved": kwargs.get("preserve_date") or None}

    save_operation.outcome, save_operation.before = "saved", None
    monkeypatch.setattr(sega_writer, "_save_operation", save_operation)
    return (*sega_chat, saves, save_operation)


def _checked(client, course_id, period, answers, read, answer=None):
    _page(client, course_id, period, "compute")
    job = _ask(client, course_id, "Send Partial 1 to SEGA", answers, answer or {"intent": "sega", "period": str(period)})
    _check(client, course_id, job["id"])
    check = _finished(course_id, job["id"])
    shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/check/{check['id']}").text
    return job, check, shown


def _save(client, course_id, job_id, typed, date):
    return client.post(f"/courses/{course_id}/content-assistant/{job_id}/sega/save",
                       data={"csrf": routes_content._csrf(_professor_id(course_id), course_id),
                             "confirm_sega": typed, "date": date}, headers={"HX-Request": "true"})


def _saved_job():
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        save = jobs.recent(owner=OWNER, kind=course_sega.SAVE_KIND)[0]
        if save["status"] in ("done", "failed"):
            return save
        time.sleep(0.02)
    pytest.fail("The SEGA save did not finish.")


def test_a_save_writes_todays_date_when_sega_has_none(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    job, check, shown = _checked(client, course_id, period, answers, read)
    assert check["result"]["date"] == "" and "data-sega-save" in shown and 'data-sega-date="new"' in shown
    assert TODAY in shown and "SAVE WEIGHTS-TEST PARCIAL 1" in shown

    wrong = _save(client, course_id, job["id"], "SAVE", TODAY)
    assert wrong.status_code == 409 and "SAVE WEIGHTS-TEST PARCIAL 1" in wrong.text and not saves
    started = _save(client, course_id, job["id"], "  save   weights-test  parcial 1 ", TODAY)
    assert started.status_code == 200 and "data-sega-save-result" in started.text
    save = _saved_job()
    assert save["status"] == "done" and save["result"]["verified"] == 2
    (call,) = saves
    assert call["operation"]["sega_date"] == TODAY and call["operation"]["origin"] == "chat"
    assert call["operation"]["planned"] == job["result"]["sega"]["values"]
    assert call["write_date"] and not call["preserve_date"] and call["expected_date"] == "" and call["strict"]
    assert call["user"] == "synthetic-user" and call["replacement_baseline"] is None

    shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/save/{save['id']}").text
    assert 'data-sega-save-result="saved"' in shown and "hx-trigger" not in shown and TODAY in shown
    page = client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert "data-sega-save-load" in page and "data-sega-check-load" not in page
    # A second confirmation shows the same save instead of starting another.
    again = _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY)
    assert again.status_code == 200 and len(saves) == 1
    assert "Started a SEGA save" in jobs.get(job["id"], owner=OWNER)["result"]["proposal"]["memo"]


def test_a_save_keeps_the_date_sega_already_has(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    read.date = "05/12/2026"
    job, check, shown = _checked(client, course_id, period, answers, read)
    assert 'data-sega-date="keep"' in shown and "05/12/2026" in shown
    assert _save(client, course_id, job["id"], "GUARDAR WEIGHTS-TEST PARCIAL 1", "05/12/2026").status_code == 200
    _saved_job()
    (call,) = saves
    assert call["preserve_date"] and not call["write_date"] and call["expected_date"] is None
    assert call["operation"]["sega_date"] == "05/12/2026"


def test_a_date_the_professor_asks_for_replaces_segas(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    read.date = "05/12/2026"
    job, check, shown = _checked(client, course_id, period, answers, read,
                                 {"intent": "sega", "period": str(period), "date": "2026-12-12"})
    assert job["result"]["sega"]["date"] == "12/12/2026"
    assert "Evaluation date: **12/12/2026**, as you asked." in job["result"]["answer"]["text"]
    assert answers["sent"]["today"] == "2026-12-20"
    assert 'data-sega-date="replace"' in shown and "05/12/2026 → 12/12/2026" in shown
    assert _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", "12/12/2026").status_code == 200
    _saved_job()
    (call,) = saves
    assert call["write_date"] and call["expected_date"] == "05/12/2026" and call["operation"]["sega_date"] == "12/12/2026"


def test_an_impossible_date_gets_no_card(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    _page(client, course_id, period, "compute")
    job = _ask(client, course_id, "Send Partial 1 to SEGA dated 40/13", answers,
               {"intent": "sega", "period": str(period), "date": "2026-13-40"})
    assert "Say the evaluation date as day, month and year." in job["result"]["answer"]["text"]
    assert not job["result"].get("sega")


def test_the_save_refuses_without_a_clean_check_or_with_a_moved_date(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    _page(client, course_id, period, "compute")
    job = _send(client, course_id, period, answers)
    assert _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY).status_code == 409  # no check yet

    read.rows = {ana.matricula: {"grade": 3.0, "source": "select"}}
    job, check, shown = _checked(client, course_id, period, answers, read)
    assert "data-sega-blocked" in shown and "data-sega-save" not in shown
    refused = _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY)
    assert refused.status_code == 409 and "found no conflicts" in refused.text

    read.rows = {}
    job, check, shown = _checked(client, course_id, period, answers, read)
    moved = _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", "19/12/2026")
    assert moved.status_code == 409 and "date to write changed" in moved.text
    _set_grade(period, ana.id, 1.0)
    changed = _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY)
    assert changed.status_code == 409 and not saves


def test_an_unreadable_sega_date_offers_no_save(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    read.date = None
    job, check, shown = _checked(client, course_id, period, answers, read)
    assert check["result"]["ready"] and 'data-sega-date="unreadable"' in shown and "data-sega-save" not in shown
    refused = _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY)
    assert refused.status_code == 409 and "could not read the evaluation date" in refused.text and not saves


def test_a_closed_sega_period_offers_no_save_and_quotes_sega(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    read.closed = "Ya se ha realizado el cierre de ordinarios"
    job, check, shown = _checked(client, course_id, period, answers, read)
    assert check["result"]["ok"] and check["result"]["closed"] and not check["result"]["ready"]
    assert "data-sega-closed" in shown and "“Ya se ha realizado el cierre de ordinarios”" in shown
    assert "data-sega-confirm" not in shown and "data-sega-blocked" not in shown
    refused = _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY)
    assert refused.status_code == 409 and not saves

    read.closed = ""  # closed, with no notice on SEGA's page: the card still says closed
    job, check, shown = _checked(client, course_id, period, answers, read)
    assert "data-sega-closed" in shown and "data-sega-notice" not in shown


def test_a_grade_changed_just_before_the_click_stops_the_save(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    job, check, shown = _checked(client, course_id, period, answers, read)
    fake.before = lambda: _set_grade(period, ana.id, 1.0, status="dry_run_ok")
    assert _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY).status_code == 200
    save = _saved_job()
    assert save["status"] == "failed" and save["result"]["error"] == course_sega.REFUSED
    assert "changed" in save["result"]["detail"]
    shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/save/{save['id']}").text
    assert 'data-sega-save-result="refused"' in shown


def test_an_unverified_save_says_so_and_is_not_retried(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    fake.outcome = "unknown"
    job, check, shown = _checked(client, course_id, period, answers, read)
    _save(client, course_id, job["id"], "SAVE WEIGHTS-TEST PARCIAL 1", TODAY)
    save = _saved_job()
    assert save["status"] == "failed" and save["result"]["outcome"] == "unknown" and len(saves) == 1
    shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/save/{save['id']}").text
    assert 'data-sega-save-result="unknown"' in shown
