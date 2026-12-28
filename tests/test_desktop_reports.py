"""Switches, reports and Admin between the desktop app and the cloud."""

import json
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from musai import observability, paths, switches
from musai.desktop import account, report
from musai.models import AuditLog, JobRequest
from tests.test_run_modes import start


@pytest.fixture
def computer(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=__import__("sqlalchemy.pool", fromlist=["x"]).StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(report, "engine", engine)
    return engine


def test_a_report_has_codes_and_no_words(computer):
    now = datetime.utcnow()
    with Session(computer) as sess:
        sess.add(JobRequest(kind="content_apply", status="failed", created_at=now, finished_at=now, requested_by="ana@uach.mx",
                            params_json='{"prompt": "SECRET"}', result_json=json.dumps({
                                "error": "SECRET Ana Núñez 8.5", "traceback": "SECRET", "diagnostics_error_code": "TimeoutError",
                                "steps": [{"msg": "SECRET"}]})))
        sess.add(JobRequest(kind="old", requested_by="ana@uach.mx", status="running", created_at=now - timedelta(days=3)))  # cut off long ago
        sess.add(JobRequest(kind="course_backup", requested_by="ana@uach.mx", status="done", created_at=now, finished_at=now, result_json='{"ok": true}'))
        sess.add(JobRequest(kind="messages", requested_by="ana@uach.mx", status="running", created_at=now))
        sess.add(JobRequest(kind="after", requested_by="ana@uach.mx", status="done", created_at=now, finished_at=now))
        sess.add(AuditLog(action="sega.saved", detail_json='{"SECRET": 1}'))
        sess.add(AuditLog(action=observability.HTTP_ERROR, detail_json=json.dumps({
            "route": "/courses/{course_id}", "status_code": 500, "error_code": "KeyError", "job_id": 4, "note": "SECRET", "release": "has a space"})))
        sess.commit()
    sent = report.batch(0, 0, email="ana@uach.mx")
    assert "SECRET" not in json.dumps(sent) and "ana@" not in json.dumps(sent)
    assert [(job["kind"], job["status"], job["code"]) for job in sent["jobs"]] == [("content_apply", "failed", "TimeoutError"), ("course_backup", "done", "")]
    assert sent["jobs_to"] == 3  # the one still running, and the ones after it, wait for the next check-in
    assert [event["detail"] for event in sent["events"]] == [{"route": "/courses/{course_id}", "status_code": 500, "error_code": "KeyError"}]
    again = report.batch(sent["jobs_to"], sent["events_to"], email="ana@uach.mx")
    assert again["jobs"] == again["events"] == [] and again["jobs_to"] == 3 and again["events_to"] == sent["events_to"]


def test_a_report_never_counts_the_work_of_another_professor(computer):
    now = datetime.utcnow()
    with Session(computer) as sess:
        for who, hours in (("ana@uach.mx", 5), ("ana@uach.mx", 1), ("mark@uach.mx", 0)):
            sess.add(JobRequest(kind=f"by_{who[:3]}", status="done", requested_by=who, created_at=now - timedelta(hours=hours),
                                finished_at=now))
        sess.add(AuditLog(action=observability.HTTP_ERROR, detail_json="{}", created_at=now - timedelta(hours=1)))
        sess.commit()
    mark = report.batch(0, 0, email="mark@uach.mx", since=now - timedelta(minutes=5))
    assert [job["kind"] for job in mark["jobs"]] == ["by_mar"] and mark["events"] == []
    assert len(report.batch(0, 0, email="ana@uach.mx", since=now - timedelta(hours=2))["jobs"]) == 1


def test_versions():
    assert switches.too_old("0.1.0-beta.4", "0.1.0-beta.5") and switches.too_old("0.1.0-beta.9", "0.1.0-beta.10")
    assert switches.too_old("0.1.0-beta.10", "0.1.0") and not switches.too_old("0.1.0", "0.1.0-beta.10")
    assert not switches.too_old("0.1.0-beta.5", "0.1.0-beta.5") and not switches.too_old(f"0.1.0-beta.5 {'a' * 64}", "0.1.0-beta.5")
    assert switches.too_old("0.1.0-alpha.3", "0.1.0-beta") and switches.too_old("0.1.0-beta", "0.1.0-beta.1")
    assert switches.too_old("0.1.0-beta", "0.2.0") and switches.too_old("0.9.9", "0.10.0")
    assert not switches.too_old("0.2.0", "0.2.0") and not switches.too_old("0.1.0", "") and not switches.too_old("", "9.9.9")


def test_the_suite_never_sees_the_owners_gemini_key():
    """`.env` on the owner's computer holds a key that costs money (Codex, December 28, 2026)."""
    from musai.ai import gemini
    from musai.config import settings

    assert settings.gemini_api_key == "" and gemini._access() == ("", "", "no_key")
    assert gemini.generate(system="", contents="").reason == "no_key"


def test_the_apps_side_of_the_switches(monkeypatch):
    from musai import scheduled_work
    from musai.ai import gemini
    from musai.automation import sega_writer

    assert switches.on(switches.SEGA)  # nobody tells the owner's own installation to stop
    monkeypatch.setattr(paths, "MODE", paths.DESKTOP)
    saved = {"key": "k", "checked": account.time.time(), "access": "approved", "email": "ana@uach.mx", "off": list(switches.NAMES)}
    monkeypatch.setattr(account, "_loaded", True)
    monkeypatch.setattr(account, "_saved", saved)
    assert scheduled_work.enabled() is False
    asked = []
    monkeypatch.setattr(account, "check_now", lambda every: asked.append(every))
    assert gemini.generate(system="", contents="").reason == "paused" and asked == [60]
    monkeypatch.setattr(account, "check_now", lambda every: saved.update(off=[]))  # on again since the last check-in
    monkeypatch.setattr(account, "for_ai", lambda: ("", "offline"))
    assert gemini.generate(system="", contents="").reason == "offline"
    saved["off"] = list(switches.NAMES)
    monkeypatch.setattr(sega_writer, "_browser_scope", lambda *a: pytest.fail("SEGA was opened"))
    with pytest.raises(sega_writer.SaveRefused, match="paused for everyone"):
        sega_writer._save_operation({}, "", "", actor="", headless=True, session=None, replacement_baseline=None, preserve_date=False)
    saved["off"] = None  # an answer without the switches stops nothing
    assert scheduled_work.enabled() is True and account.status() == "ok"
    saved["minimum"] = "99.0.0"
    assert account.status() == "outdated" and account.signed_in() is None


CLOUD = '''
import json, re
from datetime import datetime
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from musai import switches
from musai.config import settings
from musai.db import engine, init_db
from musai.models import AuditLog, DesktopDevice, JobRequest, Professor, UseCount
from musai.web import auth, routes_app
from musai.web.app import app
init_db()
out, headers = {}, lambda key: {"Authorization": "Bearer " + key * 43}
with Session(engine) as sess:
    for name, access, key in (("owner", "approved", "o"), ("ana", "approved", "a"), ("new", "pending", "n")):
        person = Professor(email=name + "@uach.mx", full_name=name.title(), access=access); sess.add(person); sess.commit()
        sess.add(DesktopDevice(professor_id=person.id, secret_hash=routes_app.digest(key * 43), app_version="0.1.0")); sess.commit()
now = datetime.utcnow().isoformat()
job = {"kind": "course_backup", "status": "failed", "created": now, "finished": "2999-01-01T00:00:00", "code": "TimeoutError", "release": "x"}
event = {"action": "diagnostics.http_error", "at": now, "detail": {"route": "/x", "note": "SECRET", "status_code": 500, "error_code": "Key Error SECRET"}}
sent = {"version": "0.1.0", "jobs": [job], "jobs_to": 9, "events": [event], "events_to": 7,
        "use": {now[:10]: {"chat.dates.approved": 2, "Ana SECRET": 1}}}
def rows():
    with Session(engine) as sess:
        return [[r.requested_by, r.kind, r.status, r.finished_at.year, r.result_json] for r in sess.exec(select(JobRequest))], [
            [r.actor, r.detail_json] for r in sess.exec(select(AuditLog).where(AuditLog.action == "diagnostics.http_error"))]
with TestClient(app, base_url="https://cloud", follow_redirects=False) as c:
    post = lambda path, key, body={}: c.post(path, json=body, headers=headers(key))
    first = post("/app/checkin", "a", sent); second = post("/app/checkin", "a", sent)  # the answer was lost: sent again
    out["read"] = [first.json()["read"], second.json()["read"]]; out["rows"] = rows()
    with Session(engine) as sess:
        out["use"] = [[r.actor, r.device_id > 0, r.what, r.count] for r in sess.exec(select(UseCount))]
    out["pending"] = [post("/app/checkin", "n", sent).status_code, len(rows()[0])]
    out["bad"] = [post("/app/checkin", "a", {"jobs": [{**job, "status": "running"}], "jobs_to": 20}).status_code,
                  post("/app/checkin", "a", {"events": [{**event, "action": "sega.saved"}], "events_to": 20}).status_code,
                  post("/app/checkin", "a", {"jobs": [job] * 201, "jobs_to": 20}).status_code]
    out["links"] = [post("/app/admin-link", "a").status_code, c.post("/app/admin-link").status_code]
    out["no_ticket"] = c.get("/app/admin").headers["location"]
    ticket = post("/app/admin-link", "o").json()["ticket"]
    out["trade_a_ticket"] = c.post("/app/token", json={"code": ticket, "verifier": "x"}).status_code
    opened = c.get("/app/admin?ticket=" + ticket); out["opened"] = opened.headers["location"]
    page = c.get("/admin").text; out["still_locked"] = "/admin/unlock" in page and "Every desktop app" not in page
    c.cookies.clear(); out["ticket_twice"] = [c.get("/app/admin?ticket=" + ticket).headers["location"], c.get("/admin").status_code]
    c.get("/app/admin?ticket=" + post("/app/admin-link", "o").json()["ticket"])
    from musai.web import routes_admin
    csrf = re.search('name="csrf" value="([^"]+)"', c.get("/admin").text)[1]
    out["locked_switch"] = c.post("/admin/settings/switches", data={"csrf": csrf}).status_code
    routes_admin._unlocked = lambda request: True
    csrf = re.search('name="csrf" value="([^"]+)"', c.get("/admin?tab=settings").text)[1]
    out["people"] = "App 0.1.0" in c.get("/admin?tab=people").text; out["outcomes"] = "Course backup" in c.get("/admin").text
    out["settings"] = "Every desktop app" in c.get("/admin?tab=settings").text
    out["saved"] = [c.post("/admin/settings/switches", data={"csrf": csrf, "on": ["scheduled_work", "sega_save"], "minimum": m, "release": "0.2.0 " + "a" * 64}).headers["location"].split("=")[-1] for m in ("0.2.0", "two")]
    out["public"] = "/v0.2.0/MUSAI-win-Setup.exe" in c.get("/download").headers["location"]
    told = post("/app/checkin", "a").json(); out["told"] = [told["off"], told["minimum"], told["owner"], told["release"][:6]]
    out["owner"] = post("/app/checkin", "o").json()["owner"]
    ask = lambda: c.post("/app/gemini/v1beta/models/gemini-3.5-flash-lite:generateContent", content=b"{}", headers=headers("a")).json()["error"]["message"]
    out["ai"] = [ask()]
    c.post("/admin/settings/switches", data={"csrf": csrf, "on": list(switches.NAMES), "minimum": "0.2.0", "release": "0.2.0 " + "a" * 64}); post("/app/checkin", "a", {"version": "0.1.0"}); out["ai"].append(ask())
print(json.dumps(out))
'''


def test_the_clouds_side(tmp_path):
    seen = start("cloud", CLOUD, tmp_path, DATABASE_URL="sqlite:///./cloud.db", SESSION_SECRET="s" * 40, ADMIN_EMAIL="owner@uach.mx",
                 GEMINI_API_KEY="x", GOOGLE_CLIENT_ID="x", GOOGLE_CLIENT_SECRET="y", ADMIN_PANEL_PASSWORD_HASH="x")
    assert seen["read"] == [[9, 7], [9, 7]]
    jobs, events = seen["rows"]
    assert len(jobs) == 1 and jobs[0][:3] == ["ana@uach.mx", "course_backup", "failed"] and jobs[0][3] < 2999
    assert "TimeoutError" in jobs[0][4] and events == [["ana@uach.mx", '{"route": "/x", "status_code": 500}']]
    assert seen["use"] == [["ana@uach.mx", True, "chat.dates.approved", 2]], "told twice, counted once"
    assert seen["pending"] == [200, 1] and seen["bad"] == [422] * 3
    assert seen["links"] == [403, 401] and seen["no_ticket"] == "/" and seen["trade_a_ticket"] == 401
    assert seen["opened"] == "/admin" and seen["still_locked"] and seen["ticket_twice"] == ["/", 303]
    assert seen["locked_switch"] == 403 and seen["settings"] and seen["people"] and seen["outcomes"]
    assert seen["saved"] == ["switches", "not_saved"] and seen["told"] == [["ai"], "0.2.0", False, "0.2.0 "] and seen["public"] and seen["owner"] is True
    assert seen["ai"] == ["MUSAI:paused", "MUSAI:outdated"]
