"""Background-job ownership, and the web routes a second professor will actually touch.

Job ids are small sequential integers. With one user that is fine; with two it is an
enumerable window into a colleague's course names, group codes and error messages — which is
why `jobs.get` takes an owner and these tests exist.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine

from musai import jobs
from musai.models import JobRequest


@pytest.mark.parametrize("page, data", [
    ("hub", {}),  # the Course Builder's publish was retired on December 21, 2026
])
def test_publish_forms_require_explicit_publish_intent(sign_in, my_course, monkeypatch, page, data):
    from musai.web.app import app
    from musai.coursebuild import jobs as publishing

    _, course_id = my_course
    path = f"/courses/{course_id}/{page}/publish"
    client = sign_in(TestClient(app))
    launched = []

    def start(selected_course, html, section, *, dry_run, owner, **kwargs):
        launched.append((selected_course, dry_run, kwargs.get("overwrite_foreign", False)))
        return 21

    monkeypatch.setattr(publishing, "start_publish", start)
    monkeypatch.setattr(publishing, "get_job", lambda _: {"status": "pending", "result": {}})
    if page == "hub":  # publishing names the previewed page (Codex, December 19)
        import re

        preview = client.post(f"/courses/{course_id}/hub/save", data={})
        data = {**data, "revision": re.search(r'name="revision" value="([0-9a-f]+)"', preview.text)[1]}
    assert client.post(path, data=data).status_code == 409
    assert not launched
    assert client.post(path, data={**data, "action": "publish"}).status_code == 200
    assert launched == [(course_id, False, False)]


def test_confirmed_date_plan_is_saved_and_previous_simulation_is_refused(sign_in, my_course, monkeypatch):
    from musai.web.app import app
    from musai.automation import credentials
    from musai.coursedates import apply
    from musai.web import routes_dates

    _, course_id = my_course
    client = sign_in(TestClient(app))
    path = f"/courses/{course_id}/cronograma/run"
    plan = object()
    identity = SimpleNamespace(username="test-professor")
    writes = []
    monkeypatch.setattr(routes_dates.store, "compose", lambda *args: (None, None, None, plan))
    monkeypatch.setattr(credentials, "resolve_for_professor", lambda *args, **kwargs: identity)
    monkeypatch.setattr(jobs, "running_for", lambda *args, **kwargs: None)
    monkeypatch.setattr(jobs, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(jobs, "start", lambda kind, *, owner, params, work, writes=None: work(21))
    monkeypatch.setattr(routes_dates, "_work", lambda request, receipt, owner: JSONResponse(receipt))

    def save_dates(*, plan, dry_run, identity, **kwargs):
        writes.append((plan, dry_run, identity))
        return {"ok": True}

    monkeypatch.setattr(apply, "apply_plan", save_dates)
    assert client.post(path, data={"action": "dryrun"}).status_code == 409
    assert client.post(path, data={"action": "apply"}).status_code == 409
    assert not writes
    assert client.post(path, data={"confirm": "apply"}).json() == {"ok": True, "action": "apply"}
    assert writes == [(plan, False, identity)]


@pytest.fixture
def job_db(monkeypatch, tmp_path):
    """A private DB for the job store — **on disk, not in memory.**

    🔴 The file is the point, and it cost an afternoon to learn why. This fixture used to be
    `sqlite:///:memory:` with a `StaticPool`, which is the standard recipe and is wrong the
    moment a test starts a thread. `StaticPool` hands **one** `sqlite3` connection to every
    caller; `jobs.start` then has a worker thread writing on it while the polling loop reads on
    it, and two SQLAlchemy Sessions on one connection do not share a transaction boundary —
    the reader's session ends the transaction the writer is still inside, and the writer's
    `status="done"` is silently rolled back.

    The symptom was a test that failed **17% of runs** (measured: 3 hangs in 300) with
    `job 1 never finished`, always on whichever test started the first worker thread. Nothing
    was wrong with `musai/jobs.py`; the harness was losing its writes. On a file each thread
    gets its own connection and real locking: 0 hangs in 300.

    Worth remembering beyond this file — **an intermittent red in a suite that guards restores
    is not a nuisance, it is the crying-wolf failure mode this project keeps paying for.** A
    test that fails one run in six teaches everyone to re-run it, which is precisely the
    reflex that must not exist around a destructive operation.
    """
    import musai.db as db_mod

    eng = create_engine(f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}")
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr(db_mod, "engine", eng)
    monkeypatch.setattr(jobs, "engine", eng)
    return eng


# ── ownership ─────────────────────────────────────────────────────────────────
def test_a_job_is_only_visible_to_the_professor_who_started_it(job_db):
    job_id = jobs.create(jobs.COURSE_BACKUP, owner="colleague4@uach.mx",
                         params={"group": "4-LEF-B"})

    assert jobs.get(job_id, owner="colleague4@uach.mx") is not None
    # 🔴 `None`, not a 403 and not a redacted job — a distinguishable "not yours" confirms the
    # job exists, and the params carry her group codes.
    assert jobs.get(job_id, owner="professor@uach.mx") is None


def test_a_job_that_does_not_exist_looks_exactly_like_one_that_is_not_yours(job_db):
    assert jobs.get(999999, owner="professor@uach.mx") is None


def test_recent_lists_only_your_own_jobs(job_db):
    jobs.create(jobs.MAP_COURSES, owner="colleague4@uach.mx")
    jobs.create(jobs.MAP_COURSES, owner="professor@uach.mx")
    mine = jobs.recent(owner="colleague4@uach.mx")
    assert len(mine) == 1
    assert mine[0]["owner"] == "colleague4@uach.mx"


@pytest.mark.parametrize(("mode", "expected"), [
    ("portal", ["campusvirtual.uach.mx"]),
    ("direct", ["aulas1.uach.mx", "virtual3.uach.mx"]),
])
def test_settings_refresh_uses_only_the_chosen_source_mode(job_db, sign_in, monkeypatch, mode, expected):
    from musai.web import routes_settings, routes_transfer
    from musai.web.app import app

    monkeypatch.setattr(routes_settings, "engine", job_db)
    email = "refresh-settings@uach.mx"
    client = TestClient(app)
    sign_in(client, email=email)
    saved = client.post("/settings/passwords/moodle", data={
        "username": "test-professor", "password": "test-password",
    }, follow_redirects=False)
    assert saved.status_code == 303

    visited = []

    def map_space(_job_id, _professor_id, _semester_id, period, *, source):
        visited.append(source)
        if source == "aulas1.uach.mx":
            return {"ok": False, "error": "Source unavailable"}
        return {"ok": True, "created": 1, "source": source, "semester": period}

    monkeypatch.setattr(routes_transfer, "_map_work", map_space)
    if mode == "direct":
        invalid = client.post("/settings/moodle", data={
            "mode": "direct", "sources": ["aulas1.uach.mx"], "add_host": "campusvirtual.uach.mx",
            "intent": "refresh",
        })
        assert invalid.status_code == 200
        assert "Choose at least one supported UACH Moodle space" in invalid.text
        assert not visited
    response = client.post("/settings/moodle", data={
        "mode": mode, "sources": ["aulas1.uach.mx", "virtual3.uach.mx"], "intent": "refresh",
    }, follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    job_id = int(parse_qs(urlsplit(location).query)["refresh_job"][0])
    _wait(job_id, email)
    assert visited == expected
    page = client.get(location)
    assert page.status_code == 200
    assert "moodle-refresh" in page.text and "See my courses" in page.text
    if mode == "direct":
        assert "Source unavailable" in page.text
        assert "1 added" in page.text


def test_cockpit_remembers_and_clears_each_professors_filters(job_db, sign_in, monkeypatch):
    from musai.config import settings
    from musai.models import Course, Professor, ProfessorCockpitFilters
    from musai.semesters import ensure_current_semester
    from musai.web.app import app

    owner_email = "filter-owner@uach.mx"
    monkeypatch.setattr(settings, "admin_email", owner_email)
    monkeypatch.setattr(settings, "moodle_development_space_enabled", True)
    monkeypatch.setattr("musai.web.app.engine", job_db)
    with Session(job_db) as sess:
        period = ensure_current_semester(sess)
        owner = Professor(email=owner_email)
        colleague = Professor(email="another-professor@uach.mx")
        sess.add_all([owner, colleague])
        sess.flush()
        owner_id = owner.id
        period_name = period.name
        sess.add_all([
            Course(professor_id=owner_id, semester_id=period.id, group_code="TEST-A",
                   subject="Design workshop", level=1, moodle_env="staging", moodle_server="capacitacion"),
            Course(professor_id=owner_id, semester_id=period.id, group_code="TEST-B",
                   subject="History workshop", level=1, moodle_server="virtual3"),
            Course(professor_id=colleague.id, semester_id=period.id, group_code="TEST-C",
                   subject="Biology workshop", level=1, moodle_server="virtual3"),
        ])
        sess.commit()

    client = sign_in(TestClient(app), email=owner_email)
    result = client.post("/cockpit/filters", data={
        "space": "capacitacion.uach.mx", "subject": "Design", "semester": period_name,
    }, follow_redirects=False)
    assert result.status_code == 303
    with Session(job_db) as sess:
        saved = sess.get(ProfessorCockpitFilters, owner_id)
        assert saved.space == "capacitacion.uach.mx"
        assert saved.semester == ""

    client = sign_in(TestClient(app), email=owner_email)
    page = client.get("/").text
    assert "Design workshop" in page
    assert "History workshop" not in page
    assert f'value="capacitacion.uach.mx" selected' in page
    assert "Design workshop" in client.get(f"/?semester={period_name}").text
    assert "History workshop" in client.get("/?space=virtual3.uach.mx").text
    assert "History workshop" not in client.get("/").text

    other = sign_in(TestClient(app), email="another-professor@uach.mx")
    assert "Biology workshop" in other.get("/").text
    assert "Design workshop" not in other.get("/").text

    result = client.post("/cockpit/filters", data={
        "intent": "clear", "space": "capacitacion.uach.mx", "subject": "Design", "semester": period_name,
    })
    assert "Design workshop" in result.text
    assert "History workshop" in result.text
    assert "History workshop" in client.get("/").text


# ── the double-click guard ────────────────────────────────────────────────────
def test_a_second_restore_into_the_same_course_finds_the_first_one_running(job_db):
    """🔴 The second restore deletes what the first just wrote, halfway through writing it."""
    first = jobs.create(jobs.COURSE_RESTORE, owner="colleague4@uach.mx", params={"target": 7})
    jobs.update(first, status="running")

    found = jobs.running_for("colleague4@uach.mx", jobs.COURSE_RESTORE, target=7)
    assert found and found["id"] == first


def test_a_restore_into_a_different_course_is_not_blocked(job_db):
    first = jobs.create(jobs.COURSE_RESTORE, owner="colleague4@uach.mx", params={"target": 7})
    jobs.update(first, status="running")
    assert jobs.running_for("colleague4@uach.mx", jobs.COURSE_RESTORE, target=8) is None


def test_a_finished_job_does_not_block_the_next_one(job_db):
    first = jobs.create(jobs.COURSE_RESTORE, owner="colleague4@uach.mx", params={"target": 7})
    jobs.update(first, status="done")
    assert jobs.running_for("colleague4@uach.mx", jobs.COURSE_RESTORE, target=7) is None


def test_one_professors_running_job_does_not_block_another(job_db):
    first = jobs.create(jobs.COURSE_RESTORE, owner="colleague4@uach.mx", params={"target": 7})
    jobs.update(first, status="running")
    assert jobs.running_for("professor@uach.mx", jobs.COURSE_RESTORE, target=7) is None


def test_a_stale_job_never_locks_a_professor_out_of_their_own_course(job_db):
    """A crashed worker must not make a course permanently un-restorable."""
    job_id = jobs.create(jobs.COURSE_RESTORE, owner="colleague4@uach.mx", params={"target": 7})
    jobs.update(job_id, status="running",
                created_at=datetime.utcnow() - timedelta(seconds=jobs.STALE_AFTER_S + 60))

    assert jobs.get(job_id, owner="colleague4@uach.mx")["stale"] is True
    assert jobs.running_for("colleague4@uach.mx", jobs.COURSE_RESTORE, target=7) is None


def test_a_lost_job_is_reported_as_unknown_not_as_failed(job_db):
    """🔴 `feedback_timeout_is_not_failure`: the worker vanishing says nothing about whether
    Moodle finished. Re-running a restore on a false failure is what destroys a course."""
    job_id = jobs.create(jobs.COURSE_RESTORE, owner="colleague4@uach.mx")
    jobs.update(job_id, status="running",
                created_at=datetime.utcnow() - timedelta(seconds=jobs.STALE_AFTER_S + 60))
    job = jobs.get(job_id, owner="colleague4@uach.mx")
    assert job["stale"] is True
    assert job["status"] != "failed"


# ── the worker ────────────────────────────────────────────────────────────────
def test_a_worker_that_returns_no_ok_is_a_failure_not_a_success(job_db):
    """"The function returned" is not evidence that Moodle did anything."""
    job_id = jobs.start("t", owner="x@uach.mx", work=lambda jid: {"note": "did nothing"})
    _wait(job_id, "x@uach.mx")
    assert jobs.get(job_id, owner="x@uach.mx")["status"] == "failed"


def test_a_worker_that_raises_keeps_the_message_on_the_row(job_db):
    def boom(_jid):
        raise RuntimeError("moodle said no")

    job_id = jobs.start("t", owner="x@uach.mx", work=boom)
    _wait(job_id, "x@uach.mx")
    job = jobs.get(job_id, owner="x@uach.mx")
    assert job["status"] == "failed"
    assert "moodle said no" in job["result"]["error"]
    assert "traceback" in job["result"]


def test_steps_arrive_in_order_with_timestamps(job_db):
    def work(jid):
        jobs.update(jid, step="one")
        jobs.update(jid, step="two")
        return {"ok": True}

    job_id = jobs.start("t", owner="x@uach.mx", work=work)
    _wait(job_id, "x@uach.mx")
    steps = jobs.get(job_id, owner="x@uach.mx")["result"]["steps"]
    assert [s["msg"] for s in steps] == ["one", "two"]
    assert all(s["t"] for s in steps)


def test_the_log_and_the_pages_use_the_campus_clock(job_db, monkeypatch):
    from musai.web.app import templates

    late = datetime(2026, 12, 23, 4, 35)  # UTC: still the evening before on campus
    monkeypatch.setattr(jobs, "_now", lambda: late)
    job_id = jobs.start("t", owner="x@uach.mx", work=lambda jid: jobs.update(jid, step="one") or {"ok": True})
    _wait(job_id, "x@uach.mx")
    assert jobs.get(job_id, owner="x@uach.mx")["result"]["steps"][0]["t"] == "22:35:00"
    page = templates.env.from_string("{{ (at|campus_time).strftime('%d/%m/%Y %H:%M') }}")
    assert page.render(at=late) == "22/12/2026 22:35"


def _wait(job_id: int, owner: str, timeout: float = 5.0) -> None:
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        job = jobs.get(job_id, owner=owner)
        if job and not job["running"]:
            return
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never finished")


# ── the routes ────────────────────────────────────────────────────────────────
@pytest.fixture
def client(sign_in):
    from musai.web.app import app

    return sign_in(TestClient(app, follow_redirects=False))


def test_settings_is_behind_the_gate(sign_in):
    """A signed-OUT request must not reach the page that stores passwords."""
    from musai.web.app import app

    anon = TestClient(app, follow_redirects=False)
    r = anon.get("/settings")
    assert r.status_code == 303
    assert r.headers["location"].startswith("/?next=")


def test_the_settings_page_never_renders_a_stored_password(client):
    r = client.get("/settings")
    assert r.status_code == 200
    # The input that takes a password must be empty and of type password — a rendered value,
    # even masked, would imply one can be fetched back.
    assert 'name="password"' in r.text
    assert 'name="password" value=' not in r.text


def test_the_settings_page_says_out_loud_that_musai_can_read_these(client):
    r = client.get("/settings")
    assert "can read these passwords" in r.text


def test_a_course_that_is_not_yours_is_a_404_not_a_403(client, job_db):
    """A 403 confirms the course exists, and course ids are sequential."""
    r = client.get("/courses/999999/transfer")
    assert r.status_code == 404


def test_polling_another_professors_job_returns_nothing(client, job_db):
    job_id = jobs.create(jobs.COURSE_BACKUP, owner="someone.else@uach.mx")
    r = client.get(f"/work/{job_id}")
    assert r.status_code == 404


def test_the_cockpit_lists_only_the_signed_in_professors_courses(sign_in):
    """The signed-in address in this suite is the owner's, and the dev DB's courses are his."""
    from musai.web.app import app

    c = sign_in(TestClient(app, follow_redirects=False), email="nobody.new@uach.mx")
    r = c.get("/")
    assert r.status_code == 200
    # A professor with no courses gets the empty state, not somebody else's group codes.
    assert "Bring in your Moodle courses" in r.text and 'action="/courses/bring"' in r.text
    assert "1-LED-A" not in r.text
