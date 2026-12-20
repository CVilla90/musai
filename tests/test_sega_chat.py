"""SEGA from the Course Assistant chat (task 23, step 5B-1): review, then a read-only check.

SEGA's browser read is faked at `sega._read_sega`; everything around it (the plan, the refusal of
changed grades, the recorded dry-run status) is the real code. Nothing here can write to SEGA.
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

    def read(plan, user, pwd, *, headless):
        reads.append((plan["sega_group"], plan["evaluacion"], user))
        return {mat: dict(read.rows.get(mat, {"grade": None, "source": "select_blank"})) for mat in plan["computed"]}

    read.rows = {}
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
