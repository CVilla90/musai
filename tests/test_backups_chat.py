"""Task 23 step 8A: whole-course backups through the Course Assistant chat (the owner's decisions, December 21, 2026).

"Back up this course" makes a card; its Approve starts the Management page's own backup job, once, even from
two tabs. A backup changes nothing in the course, so that one click is the only confirmation. "What backups
do I have?" is a question, answered from a list that describes each archive by its course.
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai import jobs, transfer
from musai.ai import gemini
from musai.assistant import course_backups, course_reader
from musai.db import engine
from musai.models import Course, Semester
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content, routes_transfer
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE

OWNER = "professor@uach.mx"


@pytest.fixture
def backup_chat(my_course, sign_in, monkeypatch):
    professor_id, sample_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        sample = sess.get(Course, sample_id)
        course = Course(semester_id=sample.semester_id, professor_id=professor_id, subject="Inglés II",
                        group_code="BKP-TEST", level=2, moodle_course_id="9046", moodle_server="virtual3")
        sess.add(course)
        sess.commit()
    state = {"backups": []}

    def generate(**kwargs):
        assert kwargs["profile"].name == "course_router"
        return gemini.AiResult(ok=True, text=json.dumps({"kind": state.get("kind", "backup")}), calls=1)

    def backup_work(job_id, professor_id, course_id):
        state["backups"].append((professor_id, course_id))
        return {"ok": True, "file": "respaldo-moodle2-course-9046-x-nu.mbz",
                "download": f"/courses/{course_id}/backup/download?file=respaldo-moodle2-course-9046-x-nu.mbz"}

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    monkeypatch.setattr(transfer, "identity_for", lambda professor: object())
    monkeypatch.setattr(routes_transfer, "_backup_work", backup_work)
    return sign_in(TestClient(app)), course.id, state


def _csrf(course_id):
    with Session(engine) as sess:
        return routes_content._csrf(sess.get(Course, course_id).professor_id, course_id)


def _ask(client, course_id, prompt):
    sent = client.post(f"/courses/{course_id}/content-assistant/propose", data={"csrf": _csrf(course_id), "prompt": prompt})
    assert sent.status_code == 200, (sent.status_code, sent.text[:300])
    return wait(OWNER)


def _start(client, course_id, job_id):
    return client.post(f"/courses/{course_id}/content-assistant/{job_id}/backup/start",
                       data={"csrf": _csrf(course_id)}, headers={"HX-Request": "true"})


def _finished(backup_job):
    return wait(OWNER, kind=jobs.COURSE_BACKUP)["id"] == backup_job


def test_a_whole_course_backup_starts_on_approve_and_only_once(backup_chat):
    client, course_id, state = backup_chat
    job = _ask(client, course_id, "haz un respaldo del curso")
    result = job["result"]
    card = result["backup"]
    assert result["route"] == "backup" and card["approval"] and card["started"] is None
    assert "**Back up BKP-TEST · Inglés II.**" in result["answer"]["text"] and "Nothing in the course changes" in result["answer"]["text"]
    assert state["backups"] == []  # nothing starts with the card

    started = _start(client, course_id, job["id"])
    assert started.status_code == 200 and "data-backup-started" in started.text
    stored = routes_content._job(OWNER, course_id, job["id"])["result"]["backup"]
    assert stored["started"] and f'hx-get="/work/{stored["started"]}"' in started.text
    assert _finished(stored["started"]) and state["backups"] == [(state["backups"][0][0], course_id)]
    backup = jobs.get(stored["started"], owner=OWNER)
    assert backup["kind"] == jobs.COURSE_BACKUP and backup["params"]["via"] == "course_assistant"
    # Another tab, or a second click, gets the same job: never a second backup.
    again = _start(client, course_id, job["id"])
    assert f'hx-get="/work/{stored["started"]}"' in again.text and len(state["backups"]) == 1
    # The chat shows the receipt on reload, through the same job card.
    page = client.get(f"/courses/{course_id}/workspace/content?proposal={job['id']}")
    assert f'/work/{stored["started"]}' in page.text


def test_a_backup_already_running_is_shown_instead_of_a_second_one(backup_chat, monkeypatch):
    client, course_id, state = backup_chat
    job = _ask(client, course_id, "back up this course")
    monkeypatch.setattr(jobs, "running_for", lambda owner, kind, target=None: {"id": 98765})
    started = _start(client, course_id, job["id"])
    assert "already running" in started.text and 'hx-get="/work/98765"' in started.text and state["backups"] == []


def test_an_altered_card_or_a_course_without_moodle_or_password_is_refused(backup_chat, monkeypatch):
    client, course_id, state = backup_chat
    job = _ask(client, course_id, "back up this course")
    jobs.update(job["id"], result={"backup": {**job["result"]["backup"], "approval": "0" * 64}})
    refused = _start(client, course_id, job["id"])
    assert "data-backup-refused" in refused.text and "already started" in refused.text and state["backups"] == []

    def no_login(professor):
        raise transfer.TransferRefused("No Moodle password")

    monkeypatch.setattr(transfer, "identity_for", no_login)
    text = _ask(client, course_id, "back up this course")["result"]["answer"]["text"]
    assert "no Moodle password saved" in text
    # The chat refuses a course with no Moodle id before this; the planner refuses it too.
    unmapped = type("C", (), {"id": course_id, "moodle_course_id": None, "group_code": "BKP-TEST", "subject": "x"})()
    turn = course_backups.propose(professor=None, course=unmapped, lang="en", chat_job=job["id"])
    assert "has no Moodle course id" in turn["answer"]["text"] and "backup" not in turn


def test_backup_requests_reach_the_router():
    for prompt in ("haz un respaldo", "back up this course", "respalda todo el curso", "make a backup before I change it"):
        assert course_reader.needs_router(prompt), prompt
    assert course_reader.BACKUP in course_reader.ROUTER_SCHEMA["properties"]["kind"]["enum"]


# ── the list ─────────────────────────────────────────────────────────────────

def _archive(folder: Path, name: str) -> Path:
    path = folder / name
    path.write_bytes(b"\x1f\x8b fake")
    return path


def test_the_list_describes_each_backup_by_its_course_newest_first(tmp_path, my_course, monkeypatch):
    professor_id, sample_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        sample = sess.get(Course, sample_id)
        semester = sess.get(Semester, sample.semester_id).name
        english = Course(semester_id=sample.semester_id, professor_id=professor_id, subject="Inglés I", group_code="LIST-A",
                         level=1, moodle_course_id="7001", moodle_server="virtual3")
        # The same Moodle course id on another Moodle space is another course.
        training = Course(semester_id=sample.semester_id, professor_id=professor_id, subject="Inglés III",
                          group_code="LIST-CAP", level=3, moodle_course_id="7001", moodle_server="capacitacion",
                          moodle_env="staging")
        sess.add(english)
        sess.add(training)
        sess.commit()
    manifests = {
        "respaldo-moodle2-course-7001-a-20261201-0900-nu.mbz": {"wwwroot": "https://virtual3.uach.mx", "backup_date": "1796115600", "activities": 83},
        "respaldo-moodle2-course-7001-b-20261210-0900-nu.mbz": {"wwwroot": "https://capacitacion.uach.mx", "backup_date": "1796893200", "activities": 12},
        "respaldo-moodle2-course-5555-gone-20261205-0900-nu.mbz": {"wwwroot": "https://virtual3.uach.mx", "backup_date": "1796461200",
                                                                   "activities": 40, "fullname": "4ED-A - INGLES IV"},
        "respaldo-moodle2-course-7001-users-20261211-0900.mbz": {"wwwroot": "https://virtual3.uach.mx", "backup_date": "1796979600",
                                                                 "activities": 83, "includes_users": None},
        "1796979600_respaldo-moodle2-course-7001-upload-nu.mbz": {"wwwroot": "https://virtual3.uach.mx", "backup_date": "1796979600"},
    }
    for name in manifests:
        _archive(tmp_path, name)
    monkeypatch.setattr(transfer, "upload_dir", lambda professor: tmp_path)
    monkeypatch.setattr(course_backups, "_manifest", lambda path: {
        "ok": True, "includes_users": False, "bytes": 52_686_562, "fullname": None, **manifests[path.name]})
    professor = type("P", (), {"id": professor_id, "email": OWNER})()

    rows = course_backups.archives(professor)
    assert [row["file"] for row in rows] == ["respaldo-moodle2-course-7001-b-20261210-0900-nu.mbz",
                                            "respaldo-moodle2-course-5555-gone-20261205-0900-nu.mbz",
                                            "respaldo-moodle2-course-7001-a-20261201-0900-nu.mbz"]
    newest, gone, oldest = rows
    assert (newest["group"], newest["subject"], newest["level"], newest["moodle_space"]) == (
        "LIST-CAP", "Inglés III", 3, "capacitacion.uach.mx")
    assert (oldest["group"], oldest["subject"], oldest["semester"], oldest["activities"], oldest["mb"]) == (
        "LIST-A", "Inglés I", semester, 83, 50.2)
    assert gone["group"] is None and gone["moodle_name"] == "4ED-A - INGLES IV"
    assert newest["made_at"] > oldest["made_at"]

    # The reader's tool lists the same rows, without file names, for this professor only.
    tool = course_reader.course_tools(english.id, lambda: ({}, 0), professor)[-1]
    assert tool.__name__ == "course_backups"
    listed = tool()
    assert listed["count"] == 3 and all("file" not in row for row in listed["backups"])
    assert [row["this_course"] for row in listed["backups"]] == [False, False, True] and listed["this_course"] == 1
    assert listed["backups"][2]["summary"] == f"LIST-A · Inglés I · semester {semester} · made {oldest['made_at']} · 83 activities · 50.2 MB"
    assert [tool.__name__ for tool in course_reader.course_tools(sample_id, lambda: ({}, 0))] == [
        "course_contents", "date_plan", "scheduled_work"]
