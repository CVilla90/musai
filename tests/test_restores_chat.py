"""Task 23 step 8B: restoring a whole-course backup through the chat (the owner's decisions, December 21, 2026).

The card lists the backups of all the professor's courses, described; the professor picks one; the Management
page's read-only safety check shows what would be deleted; the typed RESTORE {group} starts the restore job,
which makes a safety backup first unless switched off. Held grades are allowed with a warning.
"""
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from musai import jobs, transfer
from musai.ai import gemini
from musai.assistant import course_backups, course_reader, course_restores
from musai.db import engine
from musai.models import Course
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content, routes_transfer
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE

OWNER = "professor@uach.mx"
FILES = ("respaldo-moodle2-course-9046-2ed-a-20261210-0900-nu.mbz", "respaldo-moodle2-course-9023-1ed-a-20261201-0900-nu.mbz")


@pytest.fixture
def restore_chat(my_course, sign_in, monkeypatch, tmp_path):
    professor_id, sample_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        sample = sess.get(Course, sample_id)
        course = Course(semester_id=sample.semester_id, professor_id=professor_id, subject="Inglés I",
                        group_code="RST-TEST", level=1, moodle_course_id="9023", moodle_server="virtual3")
        sess.add(course)
        sess.commit()
    for name in FILES:
        (tmp_path / name).write_bytes(b"\x1f\x8b fake")
    rows = [{"file": FILES[0], "course_id": None, "group": "2-LED-A", "subject": "Inglés II", "level": 2, "semester": "2026-2",
             "moodle_space": "virtual3.uach.mx", "moodle_name": None, "made_at": "2026-12-10 09:00", "activities": 79, "mb": 62.2},
            {"file": FILES[1], "course_id": course.id, "group": "RST-TEST", "subject": "Inglés I", "level": 1,
             "semester": "2026-2", "moodle_space": "virtual3.uach.mx", "moodle_name": None, "made_at": "2026-12-01 09:00",
             "activities": 81, "mb": 50.2}]
    state = {"kind": "restore", "pick": "0", "held": 0, "checked_at": None, "preflight_ok": True,
             "checks": [], "restores": [], "safety": [], "rows": rows}

    def generate(**kwargs):
        name = kwargs["profile"].name
        if name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": state["kind"]}), calls=1)
        assert name == "restore_chat"
        state["picked_from"] = json.loads(kwargs["contents"])
        return gemini.AiResult(ok=True, text=json.dumps({"backup": state["pick"]}), calls=1)

    def check_work(job_id, professor_id, course_id, path):
        state["checks"].append(path)
        preflight = {"ok": state["preflight_ok"], "course_id": course_id, "idc": "9023", "target_name": "1ED-A - INGLES I",
                     "target_activities": 81, "target_sections": 7, "grades_held": state["held"],
                     "refusal": "" if state["preflight_ok"] else "Moodle shows a different course.",
                     "checked_at": state["checked_at"] or time.time()}
        return {"ok": state["preflight_ok"], "preflight": preflight, "error": "" if state["preflight_ok"] else preflight["refusal"]}

    def restore_work(job_id, professor_id, course_id, path, preflight_job, force):
        state["restores"].append({"path": path, "preflight_job": preflight_job, "force": force, "after_safety": len(state["safety"])})
        return {"ok": True, "restored": True}

    def run_backup(professor, course, *, on_step=None, headless=True):
        state["safety"].append(course.id)
        return {"ok": True, "file": str(tmp_path / "respaldo-moodle2-course-9023-safety-nu.mbz")}

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    monkeypatch.setattr(transfer, "identity_for", lambda professor: object())
    monkeypatch.setattr(transfer, "upload_dir", lambda professor: tmp_path)
    monkeypatch.setattr(transfer, "run_backup", run_backup)
    monkeypatch.setattr(course_backups, "archives", lambda professor: state["rows"])
    monkeypatch.setattr(routes_transfer, "_check_work", check_work)
    monkeypatch.setattr(routes_transfer, "_restore_work", restore_work)
    return sign_in(TestClient(app)), course.id, state, tmp_path


def _csrf(course_id):
    with Session(engine) as sess:
        return routes_content._csrf(sess.get(Course, course_id).professor_id, course_id)


def _url(course_id, job_id, step):
    return f"/courses/{course_id}/content-assistant/{job_id}/restore/{step}"


def _ask(client, course_id, prompt="copy English II's content into this course"):
    sent = client.post(f"/courses/{course_id}/content-assistant/propose", data={"csrf": _csrf(course_id), "prompt": prompt})
    assert sent.status_code == 200, (sent.status_code, sent.text[:300])
    return wait(OWNER)


def _post(client, course_id, job_id, step, **form):
    if step == "run" and "check_job" not in form:  # the check the card shows, as the page sends it
        card = routes_content._job(OWNER, course_id, job_id)["result"]["restore"]
        form["check_job"] = str(card.get("check_job") or "")
    return client.post(_url(course_id, job_id, step), data={"csrf": _csrf(course_id), **form}, headers={"HX-Request": "true"})


def _checked(client, course_id, job_id, file=FILES[0], status="done"):
    _post(client, course_id, job_id, "check", file=file)
    wait(OWNER, kind=jobs.COURSE_RESTORE + ":check", status=status)
    return client.get(_url(course_id, job_id, "status"), headers={"HX-Request": "true"})


def test_the_professor_picks_a_described_backup_checks_it_and_types_the_phrase(restore_chat):
    client, course_id, state, folder = restore_chat
    job = _ask(client, course_id)
    card = job["result"]["restore"]
    assert job["result"]["route"] == "restore" and card["suggested"] == FILES[0] and not card["restore_job"]
    assert "**Restore a backup into RST-TEST · Inglés I.**" in job["result"]["answer"]["text"]
    assert "MUS+AI selected the backup" in job["result"]["answer"]["text"]
    # Gemini sees only ids and summaries, and its answer is only a preselection.
    assert [item["id"] for item in state["picked_from"]["backups"]] == ["0", "1"]
    page = client.get(f"/courses/{course_id}/workspace/content?proposal={job['id']}")
    assert "data-restore-pick" in page.text and "2-LED-A" in page.text and "Inglés II" in page.text
    assert f'value="{FILES[0]}" required checked' in page.text and "this course" in page.text

    ready = _checked(client, course_id, job["id"])
    assert 'data-restore-status="ready"' in ready.text and state["checks"] == [str(folder / FILES[0])]
    assert "81 activities in 7 sections" in ready.text and "1ED-A - INGLES I" in ready.text
    assert "holds" not in ready.text  # no grades held, no warning
    assert 'name="safety" value="yes" checked' in ready.text and "Type RESTORE RST-TEST to restore." in ready.text

    wrong = _post(client, course_id, job["id"], "run", phrase="RESTORE", safety="yes")
    assert "Type RESTORE RST-TEST exactly to restore." in wrong.text and state["restores"] == []
    started = _post(client, course_id, job["id"], "run", phrase="  restore   rst-test ", safety="yes")
    assert jobs.get(routes_content._job(OWNER, course_id, job["id"])["result"]["restore"]["restore_job"],
                    owner=OWNER)["params"]["moodle"] == {"idc": "9023", "host": "virtual3.uach.mx"}
    assert 'data-restore-status="started"' in started.text
    restore_job = routes_content._job(OWNER, course_id, job["id"])["result"]["restore"]["restore_job"]
    done = wait(OWNER, kind=jobs.COURSE_RESTORE)
    assert done["id"] == restore_job and done["params"]["via"] == "course_assistant" and done["params"]["safety_backup"]
    (restore,) = state["restores"]
    assert restore["path"] == str(folder / FILES[0]) and restore["force"] is False and restore["after_safety"] == 1
    assert done["result"]["safety_backup"]["download"].endswith("file=respaldo-moodle2-course-9023-safety-nu.mbz")
    # Another tab, or a second click, gets the same job: never a second restore.
    again = _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST", safety="yes")
    assert f'hx-get="/work/{restore_job}"' in again.text and len(state["restores"]) == 1


def test_held_grades_are_warned_and_accepted_by_the_phrase_and_the_safety_backup_can_be_off(restore_chat):
    client, course_id, state, _ = restore_chat
    state["held"], state["pick"] = 12, "none"
    job = _ask(client, course_id, "restaura un respaldo")
    assert job["result"]["restore"]["suggested"] is None
    ready = _checked(client, course_id, job["id"], FILES[1])
    assert "MUS+AI holds 12 grades for this course. The restore wipes them." in ready.text
    started = _post(client, course_id, job["id"], "run", phrase="RESTAURAR RST-TEST")  # Spanish phrase, safety off
    assert 'data-restore-status="started"' in started.text
    wait(OWNER, kind=jobs.COURSE_RESTORE)
    (restore,) = state["restores"]
    assert restore["force"] is True and state["safety"] == []


def test_every_step_out_of_order_or_altered_is_refused(restore_chat, monkeypatch):
    client, course_id, state, folder = restore_chat
    job = _ask(client, course_id)
    assert "Check the backup first" in _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST").text
    assert "Choose one of the backups" in _post(client, course_id, job["id"], "check", file="../../etc.mbz").text
    (folder / FILES[1]).unlink()
    assert "no longer on disk" in _post(client, course_id, job["id"], "check", file=FILES[1]).text
    # A stale safety check is refused by the Management page's own rule.
    state["checked_at"] = time.time() - 16 * 60
    _checked(client, course_id, job["id"])
    assert "The safety check expired" in _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST").text
    # A refused safety check offers no restore.
    state["checked_at"], state["preflight_ok"] = None, False
    refused = _checked(client, course_id, job["id"], status="failed")
    assert 'data-restore-status="refused"' in refused.text and "different course" in refused.text
    assert "Check the backup first" in _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST").text
    # A restore into this course already running.
    state["preflight_ok"] = True
    _checked(client, course_id, job["id"])
    monkeypatch.setattr(jobs, "running_for", lambda owner, kind, target=None: {"id": 1})
    assert "already running" in _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST").text
    # An altered card.
    card = routes_content._job(OWNER, course_id, job["id"])["result"]["restore"]
    jobs.update(job["id"], result={"restore": {**card, "archives": card["archives"][:1]}})
    assert "already used or changed" in _post(client, course_id, job["id"], "check", file=FILES[0]).text
    assert state["restores"] == []


def test_a_failed_safety_backup_restores_nothing(restore_chat, monkeypatch):
    _, course_id, state, folder = restore_chat
    monkeypatch.setattr(transfer, "run_backup", lambda professor, course, **kwargs: {"ok": False})
    job = jobs.start("test_restore", owner=OWNER, params={}, work=lambda job_id: None)
    with Session(engine) as sess:
        professor_id = sess.get(Course, course_id).professor_id
    result = course_restores.work(job, professor_id, course_id, str(folder / FILES[0]), 1, safety=True, force=False,
                                  restore_work=routes_transfer._restore_work)
    assert result["ok"] is False and "safety backup failed" in result["error"] and state["restores"] == []


def test_no_backups_and_restore_requests_reach_the_router(restore_chat):
    client, course_id, state, _ = restore_chat
    state["rows"] = []
    assert "no backups of your courses yet" in _ask(client, course_id)["result"]["answer"]["text"]
    for prompt in ("restaura el respaldo del 14 de agosto", "restore last week's backup"):
        assert course_reader.needs_router(prompt), prompt
    assert course_reader.RESTORE in course_reader.ROUTER_SCHEMA["properties"]["kind"]["enum"]


def _remap(course_id, **fields):
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
        for key, value in fields.items():
            setattr(course, key, value)
        sess.add(course)
        sess.commit()


def test_the_card_and_the_job_are_bound_to_the_moodle_course_and_space_offered(restore_chat):
    """Codex's step 8A finding, applied to restores: a mapping changed after the offer must not move the restore."""
    client, course_id, state, folder = restore_chat
    job = _ask(client, course_id)
    assert job["result"]["restore"]["target"] == {"idc": "9023", "host": "virtual3.uach.mx"}
    _remap(course_id, moodle_server="aulas1")
    assert "mapping changed" in _post(client, course_id, job["id"], "check", file=FILES[0]).text and state["checks"] == []
    _remap(course_id, moodle_server="virtual3")
    _checked(client, course_id, job["id"])
    _remap(course_id, moodle_course_id="9024")
    assert "mapping changed" in _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST").text
    _remap(course_id, moodle_course_id="9023")
    # Changed between the typed phrase and the job's start: the job refuses before the safety backup.
    with Session(engine) as sess:
        professor_id = sess.get(Course, course_id).professor_id
    _remap(course_id, moodle_server="aulas1")
    result = course_restores.work(0, professor_id, course_id, str(folder / FILES[0]), 1, safety=True, force=False,
                                  restore_work=routes_transfer._restore_work, expect={"idc": "9023", "host": "virtual3.uach.mx"})
    assert result["error"] == transfer.MOVED and state["safety"] == [] and state["restores"] == []


def test_a_long_list_says_how_many_backups_the_card_shows(restore_chat):
    client, course_id, state, _ = restore_chat
    state["rows"] = state["rows"] + [{**state["rows"][0], "file": f"extra-{index}.mbz"} for index in range(60)]
    job = _ask(client, course_id)
    assert len(job["result"]["restore"]["archives"]) == 50
    assert "The card shows the newest 50 of your 62 backups." in job["result"]["answer"]["text"]


def test_the_confirmation_restores_only_the_check_that_was_shown(restore_chat):
    """Codex's reproduction (December 21): check one backup, check another on the same card (another tab), then
    confirm with the first check on screen: the second backup was restored."""
    client, course_id, state, _ = restore_chat
    job = _ask(client, course_id)
    _checked(client, course_id, job["id"], FILES[0])
    first = routes_content._job(OWNER, course_id, job["id"])["result"]["restore"]["check_job"]
    _checked(client, course_id, job["id"], FILES[1])
    stale = _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST", check_job=str(first))
    assert "checked again, maybe in another tab" in stale.text and state["restores"] == []
    assert "checked again" in _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST", check_job="").text
    assert state["restores"] == []
    assert 'data-restore-status="started"' in _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST").text
    wait(OWNER, kind=jobs.COURSE_RESTORE)
    assert [restore["path"].endswith(FILES[1]) for restore in state["restores"]] == [True]


def test_a_backup_file_that_no_longer_matches_the_card_is_refused(restore_chat, monkeypatch):
    client, course_id, state, _ = restore_chat
    real = routes_transfer._check_work

    def check_work(job_id, professor_id, course_id, path):
        return {**real(job_id, professor_id, course_id, path), "archive": {"fullname": "SOMETHING ELSE", "activities": 3}}

    monkeypatch.setattr(routes_transfer, "_check_work", check_work)
    job = _ask(client, course_id)
    refused = _checked(client, course_id, job["id"])
    assert 'data-restore-status="refused"' in refused.text and "changed after the card was made" in refused.text


def test_the_management_page_refuses_a_chat_check_or_another_archive(restore_chat):
    client, course_id, state, folder = restore_chat
    job = _ask(client, course_id)
    _checked(client, course_id, job["id"])
    check = routes_content._job(OWNER, course_id, job["id"])["result"]["restore"]["check_job"]
    sent = client.post(f"/courses/{course_id}/restore", data={"archive_path": str(folder / FILES[0]), "preflight_job": check})
    assert "made in the Course Assistant" in sent.text and state["restores"] == []
    # A Management check licenses only the archive it read.
    own = jobs.start(jobs.COURSE_RESTORE + ":check", owner=OWNER, params={"target": course_id, "archive": str(folder / FILES[0])},
                     work=lambda job_id: {"ok": True})
    wait(OWNER, kind=jobs.COURSE_RESTORE + ":check")
    sent = client.post(f"/courses/{course_id}/restore", data={"archive_path": str(folder / FILES[1]), "preflight_job": own})
    assert "changed after the safety check" in sent.text and state["restores"] == []


def test_gemini_knows_which_backups_are_this_courses(restore_chat):
    client, course_id, state, _ = restore_chat
    job = _ask(client, course_id, "restore this course's latest backup")
    assert state["picked_from"]["course"] == "RST-TEST · Inglés I"
    assert [item["this_course"] for item in state["picked_from"]["backups"]] == [False, True]
    assert (job["result"]["restore"]["shown"], job["result"]["restore"]["total"]) == (2, 2)
