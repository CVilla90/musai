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
REAL_BACKUP_WORK = routes_transfer._backup_work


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

    def backup_work(job_id, professor_id, course_id, expect=None):
        state["backups"].append((professor_id, course_id))
        state["expect"] = expect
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
    # The job is bound to the Moodle course and space the card offered.
    assert card["target"] == state["expect"] == backup["params"]["moodle"] == {"idc": "9046", "host": "virtual3.uach.mx"}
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


def _remap(course_id, **fields):
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
        for key, value in fields.items():
            setattr(course, key, value)
        sess.add(course)
        sess.commit()


def test_a_card_is_bound_to_the_moodle_course_and_space_it_offered(backup_chat):
    """Codex's finding (December 21): a mapping changed after the offer moved the approved backup elsewhere."""
    client, course_id, state = backup_chat
    job = _ask(client, course_id, "back up this course")
    _remap(course_id, moodle_server="aulas1", moodle_course_id="5555")
    refused = _start(client, course_id, job["id"])
    assert "data-backup-refused" in refused.text and "mapping changed" in refused.text and state["backups"] == []
    _remap(course_id, moodle_server="virtual3", moodle_course_id="9046")
    # Changed between the approval and the job's start: the job itself refuses, before any browser.
    with Session(engine) as sess:
        professor_id = sess.get(Course, course_id).professor_id
    _remap(course_id, moodle_course_id="9047")
    result = REAL_BACKUP_WORK(0, professor_id, course_id, expect={"idc": "9046", "host": "virtual3.uach.mx"})
    assert result == {"ok": False, "error": transfer.MOVED, "refused": True}


def test_a_course_on_an_unknown_moodle_space_is_not_offered(backup_chat):
    # The chat is closed to such a course before this; the planner refuses it too.
    _, course_id, _ = backup_chat
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
        course.moodle_server = None
        turn = course_backups.propose(professor=None, course=course, lang="en", chat_job=1)
    assert "does not know which Moodle space BKP-TEST is on" in turn["answer"]["text"] and "backup" not in turn


def test_backups_and_restores_refuse_another_moodle_space(tmp_path, monkeypatch):
    """Codex's finding (December 21): the same course id on another space passed with only the id compared."""
    from musai.automation import backup
    from musai.automation.moodle_export import space_refusal

    assert space_refusal("virtual3.uach.mx", "virtual3.uach.mx", "9046") == ""
    assert space_refusal("aulas1.uach.mx", None, "9046") == ""  # nothing mapped: nothing to compare
    assert "opened on aulas1.uach.mx, but MUS+AI has this course on virtual3.uach.mx" in space_refusal(
        "aulas1.uach.mx", "virtual3.uach.mx", "9046")
    assert "an unknown Moodle space" in space_refusal(None, "virtual3.uach.mx", "9046")
    # A downloaded archive of the right id made on another space is refused and put out of reach.
    made = tmp_path / "respaldo-moodle2-course-9046-x-nu.mbz"
    made.write_bytes(b"x")
    backup.verify_download(made, {"course_id": "9046", "wwwroot": "https://virtual3.uach.mx"}, "9046", "virtual3.uach.mx")
    with pytest.raises(backup.BackupAborted, match="made on aulas1.uach.mx, not virtual3.uach.mx"):
        backup.verify_download(made, {"course_id": "9046", "wwwroot": "https://aulas1.uach.mx"}, "9046", "virtual3.uach.mx")
    assert not made.exists() and (tmp_path / (made.name + ".refused")).exists()

    # transfer hands the mapped space to the backup, the safety check and the restore.
    seen = {}
    monkeypatch.setattr(transfer, "identity_for", lambda professor: object())
    monkeypatch.setattr(transfer, "_audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer, "_mark", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer, "backup_course", lambda **kwargs: seen.setdefault("backup", kwargs) and {"ok": True})
    monkeypatch.setattr(transfer, "check_target", lambda **kwargs: seen.setdefault("check", kwargs) and {"allowed": True})
    monkeypatch.setattr(transfer, "upload_dir", lambda professor: tmp_path)
    course = Course(id=0, semester_id=0, professor_id=0, subject="x", group_code="X", moodle_course_id="9046",
                    moodle_server="virtual3")
    transfer.run_backup(object(), course)
    preflight = transfer.preflight(object(), course, None)
    assert seen["backup"]["expect_host"] == seen["check"]["expect_host"] == preflight.host == "virtual3.uach.mx"
    # A safety check made before the mapping changed does not license the restore.
    archive = tmp_path / "archive.mbz"
    archive.write_bytes(b"x")
    preflight.archive_sha256 = transfer.file_sha256(archive)
    monkeypatch.setattr(transfer, "inspect_mbz", lambda path: {"ok": True, "includes_users": False})
    monkeypatch.setattr(transfer, "_guard_archive", lambda manifest, into_course: None)
    monkeypatch.setattr(transfer, "consume_preflight", lambda job_id, owner, course_id, asked_at=None: preflight)
    monkeypatch.setattr(transfer, "restore_course", lambda **kwargs: seen.setdefault("restore", kwargs) and {"ok": True})
    professor = type("P", (), {"email": OWNER})()
    moved = Course(**{**course.model_dump(), "moodle_server": "aulas1"})
    with pytest.raises(transfer.TransferRefused, match="mapping changed"):
        transfer.run_restore(professor, moved, archive, preflight_job_id=1)
    assert "restore" not in seen
    transfer.run_restore(professor, course, archive, preflight_job_id=1)
    assert seen["restore"]["expect_host"] == "virtual3.uach.mx"
    # Codex's step 8B finding: a file replaced after the check (a same-name download, a new upload) is refused.
    seen.pop("restore")
    archive.write_bytes(b"another archive")
    with pytest.raises(transfer.TransferRefused, match="changed after the safety check"):
        transfer.run_restore(professor, course, archive, preflight_job_id=1)
    assert "restore" not in seen
    # And a new backup never takes the name of one already on disk.
    assert backup.free_name(tmp_path, "archive.mbz").name == "archive-2.mbz"
    (tmp_path / "archive-2.mbz").write_bytes(b"x")
    assert backup.free_name(tmp_path, "archive.mbz").name == "archive-3.mbz"
    assert backup.free_name(tmp_path, "new.mbz").name == "new.mbz"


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
        "ok": True, "includes_users": False, "bytes": 52_686_562, "fullname": None,
        "course_id": course_backups._COURSE_ID.search(path.name)[1], **manifests[path.name]})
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
    # This course's backups first, then the others newest first.
    assert [row["this_course"] for row in listed["backups"]] == [True, False, False] and listed["this_course"] == 1
    assert listed["backups"][0]["summary"] == f"LIST-A · Inglés I · semester {semester} · made {oldest['made_at']} · 83 activities · 50.2 MB"
    assert not listed["truncated"] and "Only" not in listed["note"]
    assert [tool.__name__ for tool in course_reader.course_tools(sample_id, lambda: ({}, 0))] == [
        "course_contents", "date_plan", "scheduled_work", "special_exams", "course_changes", "recovery_windows"]


def test_a_backup_is_tied_to_a_course_only_when_the_evidence_agrees(tmp_path, my_course, monkeypatch):
    """Codex's finding (December 21): no course is named on a conflicting file name, archive or space."""
    professor_id, sample_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        sample = sess.get(Course, sample_id)
        for group, subject in (("TIE-A", "Inglés I"), ("TIE-B", "Inglés II")):
            sess.add(Course(semester_id=sample.semester_id, professor_id=professor_id, subject=subject, group_code=group,
                            level=1, moodle_course_id="7301", moodle_server="virtual3"))
        sess.add(Course(semester_id=sample.semester_id, professor_id=professor_id, subject="Inglés IV", group_code="TIE-C",
                        level=4, moodle_course_id="7302", moodle_server="virtual3"))
        sess.commit()
    manifests = {
        "respaldo-moodle2-course-7301-two-nu.mbz": {"course_id": "7301", "wwwroot": "https://virtual3.uach.mx"},
        "respaldo-moodle2-course-7302-other-id-nu.mbz": {"course_id": "9999", "wwwroot": "https://virtual3.uach.mx"},
        "respaldo-moodle2-course-7302-no-space-nu.mbz": {"course_id": "7302", "wwwroot": None},
        "respaldo-moodle2-course-7302-ok-nu.mbz": {"course_id": "7302", "wwwroot": "https://virtual3.uach.mx"},
    }
    for name in manifests:
        _archive(tmp_path, name)
    monkeypatch.setattr(transfer, "upload_dir", lambda professor: tmp_path)
    monkeypatch.setattr(course_backups, "_manifest", lambda path: {
        "ok": True, "includes_users": False, "bytes": 1, "fullname": "MOODLE NAME", "backup_date": "1796115600",
        "activities": 1, **manifests[path.name]})
    rows = {row["file"]: row for row in course_backups.archives(type("P", (), {"id": professor_id})())}
    assert rows["respaldo-moodle2-course-7302-ok-nu.mbz"]["group"] == "TIE-C"
    for name in ("respaldo-moodle2-course-7301-two-nu.mbz", "respaldo-moodle2-course-7302-other-id-nu.mbz",
                 "respaldo-moodle2-course-7302-no-space-nu.mbz"):
        assert rows[name]["course_id"] is None and rows[name]["moodle_name"] == "MOODLE NAME", name


def test_the_reader_counts_every_backup_and_lists_this_courses_first(tmp_path, my_course, monkeypatch):
    """Codex's finding (December 21): with 51 backups, the only one of this course was cut off and not counted."""
    professor_id, _ = my_course
    rows = [{"file": f"f{index}", "course_id": 1, "group": "G", "subject": "S", "level": 1, "semester": "2026-2",
             "moodle_space": "virtual3.uach.mx", "moodle_name": None, "made_at": f"2026-12-{index:02d}",
             "activities": 1, "mb": 1.0} for index in range(1, 51)]
    rows.append({**rows[0], "file": "mine", "course_id": 424242, "group": "MINE"})
    monkeypatch.setattr(course_backups, "archives", lambda professor: rows)
    professor = type("P", (), {"id": professor_id, "email": OWNER})()
    listed = course_reader.course_tools(424242, lambda: ({}, 0), professor)[-1]()
    assert listed["count"] == 51 and listed["this_course"] == 1 and listed["listed"] == 50 and listed["truncated"]
    assert listed["backups"][0]["group"] == "MINE" and listed["backups"][0]["this_course"]
    assert "Only 50 of the 51 backups are listed" in listed["note"]
