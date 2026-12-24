import csv
import json
import re
from datetime import datetime, timedelta
from io import BytesIO, StringIO
from zipfile import ZipFile

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine

from musai import metering, observability
from musai.ai import gemini
from musai.config import settings
from musai.models import JobRequest
from musai.security import admin_password
from musai.web.app import app
from musai.web import routes_admin


def test_diagnostics_export_is_owner_only_and_contains_safe_correlated_events(tmp_path, sign_in, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'diagnostics.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    owner = "diagnostics-owner@uach.mx"
    password = "Synthetic owner password"
    private = "PRIVATE-syllabus-and-student-text"
    monkeypatch.setattr(settings, "admin_email", owner)
    monkeypatch.setattr(settings, "admin_panel_password_hash", admin_password.hash_password(password))
    monkeypatch.setattr(settings, "diagnostics_release", "pilot-42")
    monkeypatch.setattr(routes_admin, "engine", engine)
    monkeypatch.setattr(observability, "engine", engine)
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))

    def fail(case: str):
        raise HTTPException(503, f"Private failure details {case}")

    def crash():
        raise RuntimeError(private)

    app.add_api_route("/diagnostic-probe/{case}", fail)
    app.add_api_route("/diagnostic-crash", crash)

    now = datetime.utcnow()
    day = metering.today_local()
    with Session(engine, expire_on_commit=False) as sess:
        approved = JobRequest(kind="syllabus_plan", requested_by=owner, status="done",
                              created_at=now - timedelta(seconds=10), finished_at=now,
                              params_json=json.dumps({"prompt": private}),
                              result_json=json.dumps({"plan": {"title": private}, "build_job_id": 42,
                                                      "revision": 2, "release": "pilot-42"}))
        stalled = JobRequest(kind="course_message", requested_by=owner, status="running",
                             created_at=now - timedelta(days=8),
                             result_json=json.dumps({"delivery_unknown": True, "error": private}))
        progressing = JobRequest(kind="course_restore", requested_by=owner, status="running",
                                 created_at=now - timedelta(hours=3),
                                 result_json=json.dumps({"last_progress_at": now.isoformat()}))
        sess.add_all([approved, stalled, progressing])
        metering.record(sess, owner, "syllabus_draft", detail=private,
                        tokens_in=1200, tokens_out=300, day=day, model="gemini-3.5-flash-lite")
        metering.record(sess, owner, "syllabus_draft", tokens_in=99999, day=day - timedelta(days=14))
        sess.commit()

    # Provider timing and usage are measured without recording prompt or response text.
    ai = gemini.AiResult(ok=True, text=private, tokens_in=1200, tokens_out=300, calls=2,
                         model="gemini-3.5-flash-lite", thinking_tokens=45, cached_input_tokens=100)
    monkeypatch.setattr(gemini, "_generate", lambda **_: ai)
    with observability.trace_scope(job_id=approved.id) as job_reference:
        gemini.generate(system=private, contents=private, profile=gemini.Profile("syllabus_plan", 0, 12000, 120))

    path = "/admin/diagnostics"
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    assert client.post(path + "/export").status_code == 401
    sign_in(client, email="another-professor@uach.mx")
    assert client.get(path).status_code == 404
    assert client.post(path + "/export").status_code == 404
    client.cookies.clear()
    sign_in(client, email=owner)
    assert client.get(path).headers["location"] == "/admin"
    assert client.post(path + "/export").status_code == 403
    locked = client.get("/admin")
    csrf = re.search(r'name="csrf" value="([^"]+)"', locked.text)[1]
    assert client.post("/admin/unlock", data={"csrf": csrf, "password": password}).status_code == 303

    error = client.get(f"/diagnostic-probe/{private}?message={private}")
    assert error.status_code == 503
    crash_response = client.get("/diagnostic-crash")
    assert crash_response.status_code == 500 and private not in crash_response.text
    page = client.get(path)
    assert page.status_code == 200
    assert "Download diagnostics ZIP" in page.text and private not in page.text
    assert page.context["report"]["totals"]["stalled"] == 1
    assert page.context["report"]["totals"]["in_progress"] == 1
    assert page.context["report"]["totals"]["http_errors"] == 2
    assert page.text.count("Version pilot-42") == 2  # the two errors; a job from before labels shows none
    assert client.post(path + "/export", data={"csrf": "wrong"}).status_code == 403

    response = client.post(path + "/export", data={"csrf": csrf})
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(response.content)) as zipped:
        assert set(zipped.namelist()) == {"summary.csv", "use.csv", "events.jsonl", "manifest.json", "README.txt"}
        files = {name: zipped.read(name).decode() for name in zipped.namelist()}
    assert all(private not in text and owner not in text for text in files.values())
    assert json.loads(files["manifest.json"])["release"] == "pilot-42"
    rows = list(csv.DictReader(StringIO(files["summary.csv"])))
    plan = next(row for row in rows if row["workflow"] == "syllabus_plan")
    assert plan["input_tokens"] == "1200" and plan["approved_after_edits"] == "1"
    events = [json.loads(line) for line in files["events.jsonl"].splitlines()]
    audit = next(event for event in events if event.get("status_code") == 503)
    assert audit["request_id"] == error.headers["x-request-id"] and audit["route"] == "/diagnostic-probe/{case}"
    uncaught = next(event for event in events if event.get("status_code") == 500)
    assert uncaught["request_id"] == crash_response.headers["x-request-id"] and uncaught["error_code"] == "RuntimeError"
    ai_event = next(event for event in events if event["source"] == "ai")
    assert ai_event["request_id"] == job_reference and ai_event["job_id"] == approved.id
    assert ai_event["provider_attempts"] == 2 and ai_event["thinking_tokens"] == 45
    assert client.post("/admin/lock", data={"csrf": csrf}).status_code == 303
    assert client.post(path + "/export", data={"csrf": csrf}).status_code == 403
