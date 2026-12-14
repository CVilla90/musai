import io
import json
import tarfile
import time
from contextlib import contextmanager
from datetime import date
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, Session, create_engine

from musai import jobs, metering
from musai.ai.gemini import AiResult
from musai.automation.moodle_direct import MoodleSourceError
from musai.config import settings
from musai.coursebuild import activity_backup, content_agent
from musai.models import Course, Professor, Semester

EXAM = {"id": "28177", "name": "Examen Departamental · Inglés I", "module": "quiz"}
SNAPSHOT = {"format": "onetopic", "formats": ["onetopic"], "backup_activities": [EXAM],
            "quizzes": [], "sections": []}
PROMPT = "Create a backup of Examen Departamental  Inglés I."


def fixture_archive(*, course="162", users=0, scope="activity", quiz_bank=True, attempts=False):
    directory = "activities/quiz_28177"
    metadata = f"""<moodle_backup><information><original_course_id>{course}</original_course_id>
      <details><detail><type>{scope}</type></detail></details>
      <contents><activities><activity><moduleid>28177</moduleid><modulename>quiz</modulename>
      <directory>{directory}</directory></activity></activities></contents>
      <settings><setting><name>users</name><value>{users}</value></setting></settings>
    </information></moodle_backup>"""
    attempt_xml = "<attempts><attempt/></attempts>" if attempts else ""
    files = {
        "moodle_backup.xml": metadata,
        f"{directory}/module.xml": "<module id='28177'/>",
        f"{directory}/quiz.xml": "<activity><quiz><question_instances><question_instance/>"
                                  f"</question_instances>{attempt_xml}</quiz></activity>",
    }
    if quiz_bank:
        files["questions.xml"] = "<question_categories><question_category><questions><question/>"
        files["questions.xml"] += "</questions></question_category></question_categories>"
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, text in files.items():
            payload = text.encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(payload)
            tar.addfile(entry, io.BytesIO(payload))
    return data.getvalue()


def parse(target, snapshot=SNAPSHOT):
    text = json.dumps({"message": "Ready", "actions": [{"kind": "backup_activity", "target": target}]})
    return content_agent.validated(text, snapshot, hidden=True)


def test_backup_proposal_binds_the_exact_activity_and_requires_approval():
    plan = parse("Examen Departamental  Inglés I")
    assert plan.actions[0].affected == [EXAM]
    assert not content_agent.eligible_for_auto_approval(plan, hidden=True)
    assert parse("activity:28177").actions[0].affected == [EXAM]
    for target, snapshot in [("activity:413", SNAPSHOT), (EXAM["name"], {**SNAPSHOT, "backup_activities": []}),
                             (EXAM["name"], {**SNAPSHOT, "backup_activities": [EXAM, {**EXAM, "id": "9"}]})]:
        with pytest.raises(content_agent.ReviewError, match="identifiable activity"):
            parse(target, snapshot)


@pytest.mark.parametrize("options", [{"users": 1}, {"course": "163"}, {"scope": "course"},
                                     {"quiz_bank": False}, {"attempts": True}])
def test_archive_verification_rejects_wrong_scope_or_missing_or_private_data(tmp_path, options):
    path = tmp_path / "quiz.mbz"
    path.write_bytes(fixture_archive(**options))
    with pytest.raises(MoodleSourceError):
        activity_backup.verify_archive(path, course_id="162", activity=EXAM)


def test_archive_verification_counts_quiz_questions(tmp_path):
    path = tmp_path / "quiz.mbz"
    path.write_bytes(fixture_archive())
    assert activity_backup.verify_archive(path, course_id="162", activity=EXAM) == {
        "questions": 1, "bytes": path.stat().st_size,
    }


def test_backup_link_selects_exact_private_file_on_selected_host():
    origin = "https://capacitacion.uach.mx"
    name = "musai-activity-28177-1-abc.mbz"
    response = SimpleNamespace(ok=True, url=f"{origin}/backup/restorefile.php?contextid=21", text=lambda: "")
    expected = f"{origin}/pluginfile.php/7/user/backup/{name}?forcedownload=1"
    links = [f"https://another.example/pluginfile.php/7/user/backup/{name}",
             f"{origin}/pluginfile.php/7/user/backup/old.mbz", expected]
    site = SimpleNamespace(origin=origin, page=SimpleNamespace(evaluate=lambda *_: {"links": links}))
    assert activity_backup._backup_link(site, response, name) == expected


def wait(job_id, owner, status):
    limit = time.monotonic() + 5
    while time.monotonic() < limit:
        job = jobs.get(job_id, owner=owner)
        if job["status"] == status:
            return job
        time.sleep(0.02)
    pytest.fail(f"Backup request did not reach {status}: {job['status']}")


def test_assistant_button_morphs_and_download_requires_the_same_owner(tmp_path, monkeypatch, sign_in):
    from musai.web.app import app
    from musai.web import routes_content, routes_course

    db = create_engine(f"sqlite:///{(tmp_path / 'backup-ui.db').as_posix()}")
    SQLModel.metadata.create_all(db)
    for module in (jobs, routes_content, routes_course):
        monkeypatch.setattr(module, "engine", db)
    monkeypatch.setattr(settings, "moodle_development_space_enabled", True)
    monkeypatch.setattr(settings, "app_base_url", "")
    monkeypatch.setattr(metering, "record_safely", lambda *args, **kwargs: None)
    monkeypatch.setattr(activity_backup, "BACKUP_DIR", tmp_path / "archives")
    monkeypatch.setattr(routes_content, "resolve_for_professor", lambda _: object())
    entered = Event()
    release = Event()
    data = fixture_archive()
    origin = "https://capacitacion.uach.mx"
    listing = "/backup/restorefile.php?contextid=7"
    final_form = {"data": {"stage": "4"}}

    class NativeBackup:
        course_id = "162"

        def __init__(self):
            self.origin = origin
            self.page = SimpleNamespace(evaluate=self.evaluate)
            self.file_url = None

        def snapshot(self):
            return SNAPSHOT

        def evaluate(self, script, _):
            return {"links": [self.file_url]} if script == activity_backup._LINKS else False

        def submit(self, path, form, fields, button, **_):
            assert path == activity_backup.WIZARD and form == final_form and button == "submitbutton"
            assert fields["setting_root_filename"].startswith("musai-activity-28177-")
            entered.set()
            assert release.wait(4)
            self.file_url = f"{origin}/pluginfile.php/7/user/backup/{fields['setting_root_filename']}"
            return SimpleNamespace(ok=False, status=303)

        def request(self, path, **_):
            if path == listing:
                return SimpleNamespace(ok=True, url=origin + listing, text=lambda: "")
            assert path == self.file_url
            return SimpleNamespace(ok=True, body=lambda: data)

        def event(self, event, **details):
            self.on_event(event, **details)

    @contextmanager
    def connect(course_id, _, *, host="capacitacion.uach.mx"):
        assert host == "capacitacion.uach.mx"
        assert course_id == 162
        yield NativeBackup()

    def prepare_wizard(_, activity):
        assert activity == EXAM
        return final_form, listing

    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.gemini, "generate",
                        lambda **_: AiResult(ok=True, text=parse(EXAM["name"]).model_dump_json()))
    monkeypatch.setattr(activity_backup, "prepare_wizard", prepare_wizard)
    with Session(db, expire_on_commit=False) as session:
        prof = Professor(email=settings.owner_email)
        semester = Semester(name="Backup test", starts_on=date(2026, 8, 10), ends_on=date(2026, 12, 20))
        session.add_all([prof, semester])
        session.flush()
        course = Course(professor_id=prof.id, semester_id=semester.id, group_code="FCCF_Eng_I", subject="English I",
                        level=1, moodle_course_id="162", moodle_env="staging")
        session.add(course)
        session.commit()

    path = f"/courses/{course.id}/content-assistant"
    token = routes_content._csrf(prof.id, course.id)
    with TestClient(app) as client:
        sign_in(client, email=prof.email)
        response = client.post(f"{path}/propose", data={"csrf": token, "prompt": PROMPT, "auto_approve": True},
                               follow_redirects=False)
        assert response.status_code == 303
        job_id = int(response.headers["location"].split("proposal=")[1].split("#")[0])
        job = wait(job_id, prof.email, "done")
        assert job["result"]["proposal"]["actions"][0]["affected"] == [EXAM]
        assert not entered.is_set()
        assert "Create activity backup" in client.get(f"{path}/{job_id}").text
        review = f"{path}/{job_id}/review"
        download = f"{path}/{job_id}/activity-backup"
        assert client.get(download).status_code == 404
        try:
            client.post(review, data={"csrf": token, "decision": "approve"}, follow_redirects=False)
            assert entered.wait(4)
            pending = client.get(f"{path}/{job_id}").text
            assert "Preparing activity backup…" in pending and "disabled" in pending
            assert client.get(download).status_code == 404
        finally:
            release.set()
        finished = wait(job_id, prof.email, "done")
        assert finished["result"]["completed"][0]["questions"] == 1
        assert "Download backup (.mbz)" in client.get(f"{path}/{job_id}").text
        assert download in client.get(f"/courses/{course.id}/workspace/management").text
        archive = client.get(download)
        assert archive.content == data and "Examen%20Departamental" in archive.headers["content-disposition"]
        assert archive.headers["cache-control"] == "private, no-store"
        client.cookies.clear()
        sign_in(client, email="another@uach.mx")
        assert client.get(download).status_code == 404
