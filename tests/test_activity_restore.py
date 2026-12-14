import io
import json
import re
import tarfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from sqlmodel import Session, select

from musai import activitysync, jobs
from musai.ai import gemini
from musai.automation.moodle_direct import MoodleSourceError
from musai.config import settings
from musai.coursebuild import activity_restore, content_agent
from musai.models import Activity, Course
from musai.web import routes_content, routes_transfer
from tests.test_content_assistant import pilot, wait  # noqa: F401


def quiz_backup(*, users="0", kind="activity"):
    files = {
        "moodle_backup.xml": f"""<moodle_backup><information><details><detail><type>{kind}</type></detail></details>
          <contents><activities><activity><moduleid>52</moduleid><modulename>quiz</modulename>
          <directory>activities/quiz_52</directory></activity></activities></contents>
          <settings><setting><name>users</name><value>{users}</value></setting>
          <setting><name>quiz_52_userinfo</name><value>0</value></setting></settings></information></moodle_backup>""",
        "activities/quiz_52/module.xml": """<module id="52"><modulename>quiz</modulename>
          <sectionid>12</sectionid><sectionnumber>2</sectionnumber><visible>1</visible>
          <visibleold>1</visibleold></module>""",
        "activities/quiz_52/quiz.xml": """<activity moduleid="52" modulename="quiz"><quiz>
          <name>Coffee basics quiz</name><timeopen>1796760000</timeopen>
          <question_instances><question_instance><slot>1</slot></question_instance></question_instances>
          <attempts/><grades/></quiz></activity>""",
        "questions.xml": "<question_categories><question_category/></question_categories>",
    }
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, content in files.items():
            data = content.encode()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return stream.getvalue()


@pytest.mark.parametrize(("kind", "users", "error"), [
    ("course", "0", "backup of one quiz"),
    ("activity", "1", "without participant data"),
])
def test_refuses_course_and_participant_archives(tmp_path, kind, users, error):
    with pytest.raises(MoodleSourceError, match=error):
        activity_restore.stage_upload(io.BytesIO(quiz_backup(kind=kind, users=users)), tmp_path / "upload.mbz")
    assert not list(tmp_path.iterdir())


def test_prepares_hidden_quiz_for_exact_tab_without_changing_source(tmp_path):
    path, prepared = tmp_path / "upload.mbz", tmp_path / "restore.mbz"
    source = quiz_backup()
    data = activity_restore.stage_upload(io.BytesIO(source), path)
    activity_restore._for_destination(path, prepared, data, 9)
    assert path.read_bytes() == source
    with tarfile.open(prepared) as archive:
        module = ET.parse(archive.extractfile(data["module_path"])).getroot()
        assert module.findtext("sectionnumber") == "9"
        assert module.findtext("visible") == module.findtext("visibleold") == "0"
    assert activity_restore.inspect_archive(prepared)["slots"] == 1


def test_resolves_existing_tab_and_keeps_restore_manual():
    snapshot = {"format": "onetopic", "sections": [{"id": "23", "name": "Coffee"}]}
    proposal = content_agent.validated(json.dumps({"message": "Ready", "actions": [
        {"kind": "restore_activity", "section": "section:23", "name": ""},
    ]}), snapshot, hidden=True)
    assert proposal.actions[0].section == "Coffee"
    assert proposal.actions[0].section_id == "23"
    assert not content_agent.eligible_for_auto_approval(proposal, hidden=True)
    with pytest.raises(content_agent.ReviewError, match="already exists"):
        content_agent.validated(json.dumps({"message": "Ready", "actions": [
            {"kind": "restore_activity", "name": "Coffee"},
        ]}), snapshot, hidden=True)


def test_restore_verifies_location_and_slot_count(tmp_path, monkeypatch):
    path = tmp_path / "upload.mbz"
    info = activity_restore.stage_upload(io.BytesIO(quiz_backup()), path)
    action = content_agent.Action(kind="restore_activity", section="Coffee", section_id="23")
    section = {"id": "23", "name": "Coffee", "number": 7}
    preserved = {"id": 2}
    restored = {"id": 77, "name": info["title"], "module": "quiz", "visible": False, "sectionid": 23}
    modules = [preserved]
    writes = []

    def wizard(site, prepared, metadata, progress, before_submit):
        with tarfile.open(prepared) as backup:
            module = ET.parse(backup.extractfile(info["module_path"])).getroot()
        assert module.findtext("sectionnumber") == "7" and module.findtext("visible") == "0"
        before_submit()
        modules.append(restored)

    monkeypatch.setattr(activity_restore, "_restore_wizard", wizard)
    site = SimpleNamespace(origin="https://capacitacion.uach.mx", course_id="163",
                           snapshot=lambda: {"sections": [section], "quizzes": []},
                           state=lambda: {"cm": list(modules)},
                           page=SimpleNamespace(evaluate=lambda *_: 1),
                           request=lambda _: SimpleNamespace(text=lambda: "fixture"))
    assert activity_restore.restore(site, path, info, action, lambda _: None, lambda: writes.append(True))["id"] == "77"
    assert writes == [True] and modules == [preserved, restored]

    modules.pop()
    restored["sectionid"] = 24
    with pytest.raises(MoodleSourceError, match="title, tab and visibility"):
        activity_restore.restore(site, path, info, action, lambda _: None, lambda: None)


def test_activity_wizard_advances_unnamed_native_continue_but_requires_final_submit():
    calls = []

    def submit(path, form, changes, button, **kwargs):
        calls.append((path, form["data"]["stage"], button))
        return SimpleNamespace(ok=True)

    site = SimpleNamespace(submit=submit)
    for stage in ("2", "4"):
        activity_restore._advance(site, {"data": {"stage": stage}, "buttons": {}}, {})
    with pytest.raises(MoodleSourceError, match="expected restore button"):
        activity_restore._advance(site, {"data": {"stage": "16"}, "buttons": {}}, {})
    assert calls == [("/backup/restore.php", "2", None), ("/backup/restore.php", "4", None)]


def test_picker_preview_and_confirmation_are_separate(pilot, tmp_path, monkeypatch):
    client, engine, (professor_id, course_id, prod_id), writes, current = pilot
    owner = settings.owner_email
    with Session(engine) as session:
        course = session.get(Course, course_id)
        course.subject, course.moodle_fullname, course.moodle_course_id = "English II", "English II", "163"
        session.add(course)
        session.commit()

    monkeypatch.setattr(activity_restore, "BACKUP_DIR", tmp_path / "private")
    fixture_connect = routes_content.content_moodle.connect

    @contextmanager
    def connect(idc, identity, *, host="capacitacion.uach.mx"):
        assert idc == 163 and host == "capacitacion.uach.mx"
        with fixture_connect(162, identity) as site:
            site.course_id = "163"
            yield site

    def generate(**kwargs):
        assert "English II" in json.loads(kwargs["contents"])["course"]
        return gemini.AiResult(ok=True, text=json.dumps({"message": "Choose the backup", "actions": [
            {"kind": "restore_activity", "name": "Coffee"},
        ]}))

    def restore(site, path, metadata, action, progress, mark_write):
        assert isinstance(path, Path) and path.is_file()
        assert action.name == "Coffee" and metadata["title"] == "Coffee basics quiz"
        mark_write()
        current["sections"].append({"id": "123", "number": 1, "name": "Coffee", "visible": False})
        current["quizzes"].append({"id": "9922", "name": metadata["title"], "section": "123", "hidden": True})
        writes.append(("restore", action.name))
        return {"id": "9922", "name": metadata["title"], "section": "Coffee", "slots": 1, "hidden": True}

    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(activity_restore, "restore", restore)
    root = f"/courses/{course_id}/content-assistant"
    csrf = routes_content._csrf(professor_id, course_id)
    assert client.post(f"{root}/propose", data={
        "csrf": csrf, "prompt": "Create Coffee and upload a quiz backup", "hidden": "true", "auto_approve": "true",
    }, follow_redirects=False).status_code == 303
    job = wait(owner)
    url = f"{root}/{job['id']}"
    html = client.get(url).text
    assert "Choose or drop a Moodle backup" in html and "English II" in html and "New tab" in html
    assert "Restore quiz</button>" not in html and not writes
    assert client.post(f"{url}/review", data={"csrf": csrf, "decision": "approve"}).status_code == 409
    assert client.post(f"{url}/restore-confirm", data={"csrf": csrf, "token": "fake"}).status_code == 409

    response = client.post(f"{url}/restore-file", data={"csrf": csrf}, files={"archive": ("wrong.mbz", b"wrong")})
    assert "Choose a readable Moodle quiz backup" in response.text and not writes
    assert client.post(f"{url}/restore-file", data={"csrf": "wrong"},
                       files={"archive": ("coffee.mbz", quiz_backup())}).status_code == 403
    forbidden = f"/courses/{prod_id}/content-assistant/{job['id']}/restore-file"
    # The form token is bound to its course, so another course refuses it.
    assert client.post(forbidden, data={"csrf": csrf}, files={"archive": ("coffee.mbz", quiz_backup())}).status_code == 403
    response = client.post(f"{url}/restore-file", data={"csrf": csrf},
                           files={"archive": ("coffee.mbz", quiz_backup())})
    assert "Coffee basics quiz" in response.text and "Hidden from students" in response.text
    assert "Opens" in response.text and not writes
    token = re.search(r'name="token" value="([a-f0-9]+)"', response.text)[1]
    assert client.post(f"{url}/restore-confirm", data={"csrf": csrf, "token": token},
                       follow_redirects=False).status_code == 303
    done = wait(owner)
    assert done["result"]["completed"][0]["id"] == "9922"
    assert done["result"]["activity_sync"]["status"] == "synced"
    with Session(engine) as sess:
        activity = sess.exec(select(Activity).where(Activity.course_id == course_id)).one()
        assert activity.moodle_cmid == 9922 and activity.partial_id is None
    assert client.post(f"{url}/restore-confirm", data={"csrf": csrf, "token": token},
                       follow_redirects=False).status_code == 303
    assert writes == [("restore", "Coffee")]
    assert "mod/quiz/view.php?id=9922" in client.get(url).text
    assert not list((tmp_path / "private").rglob("*.mbz"))


def test_verified_whole_course_restore_syncs_fresh_destination_activities(pilot, monkeypatch):
    client, engine, (professor_id, _, course_id), _, _ = pilot
    monkeypatch.setattr(routes_transfer, "engine", engine)
    calls = []

    def restore(prof, course, path, **kwargs):
        calls.append("restore")
        return {"ok": True, "restored": True, "modules": 3}

    def read(course, professor, *, on_step):
        assert course.id == course_id and professor.id == professor_id
        assert calls == ["restore"]
        calls.append("fresh inventory")
        return {"idc": "162", "moodle_host": "virtual3.uach.mx", "tabs": [], "sections": [
            {"section": 1, "name": "Unit A", "activities": [
                {"cmid": "501", "name": "Forum", "modname": "forum"},
                {"cmid": "502", "name": "Homework", "modname": "assign"},
                {"cmid": "503", "name": "Reading", "modname": "book"},
            ]},
        ]}

    monkeypatch.setattr(routes_transfer.transfer, "run_restore", restore)
    monkeypatch.setattr(activitysync, "read", read)
    job_id = jobs.start(
        jobs.COURSE_RESTORE, owner=settings.owner_email, params={"target": course_id},
        work=lambda jid: routes_transfer._restore_work(jid, professor_id, course_id, "fixture.mbz", 2, False),
    )
    done = wait(settings.owner_email, kind=jobs.COURSE_RESTORE)
    assert done["id"] == job_id and done["result"]["activity_sync"]["created"] == 2
    assert "Activities synced" in client.get(f"/work/{job_id}").text
    with Session(engine) as sess:
        rows = sess.exec(select(Activity).where(Activity.course_id == course_id)).all()
        assert {(row.moodle_cmid, row.partial_id) for row in rows} == {(501, None), (502, None)}
