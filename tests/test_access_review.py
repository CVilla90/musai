"""The pilot access review: new professors wait for the owner, and the owner can add usage.

The owner's decisions (December 13, 2026): a new professor sees a friendly "request sent" page
until accepted in the admin panel; a banned professor sees that same page again; the owner adds
usage by hand after a confirmation, and every change is recorded.
"""

import json
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai import access, metering
from musai.config import settings
from musai.db import engine
from musai.models import AuditLog, Professor, UsageGrant
from musai.security import admin_password

OWNER = "professor@uach.mx"  # conftest names this address the owner
PASSWORD = "Synthetic admin password"


@pytest.fixture(autouse=True)
def _review_on(monkeypatch):
    monkeypatch.setattr(settings, "access_review", True)


def _address() -> str:
    return f"colleague.{uuid.uuid4().hex[:8]}@uach.mx"


def _client(sign_in, email):
    from musai.web.app import app

    return sign_in(TestClient(app, follow_redirects=False), email=email, name="Colleague A")


def _row(email) -> Professor:
    with Session(engine) as sess:
        return sess.exec(select(Professor).where(Professor.email == email)).one()


def _set(email, state):
    with Session(engine) as sess:
        prof = sess.exec(select(Professor).where(Professor.email == email)).one()
        prof.access = state
        sess.add(prof)
        sess.commit()


# ── what a professor in review sees ───────────────────────────────────────────
def test_a_new_professor_lands_on_the_request_sent_page(sign_in):
    email = _address()
    client = _client(sign_in, email)
    home = client.get("/")
    assert home.status_code == 303 and home.headers["location"] == "/pending"
    page = client.get("/pending")
    assert page.status_code == 200
    assert "Thanks for helping test MUS+AI!" in page.text
    assert "already in review" in page.text
    assert _row(email).access == access.PENDING


def test_a_professor_in_review_cannot_reach_any_cockpit_page(sign_in):
    email = _address()
    client = _client(sign_in, email)
    client.get("/pending")
    assert client.get("/settings").headers["location"] == "/pending"
    htmx = client.get("/settings", headers={"HX-Request": "true"})
    assert htmx.status_code == 403 and htmx.headers["HX-Redirect"] == "/pending"
    assert client.post("/settings/moodle", data={}).status_code == 403


def test_the_about_page_stays_open_with_the_public_layout(sign_in):
    client = _client(sign_in, _address())
    page = client.get("/about")
    assert page.status_code == 200
    assert "app-nav" not in page.text


def test_an_approved_professor_goes_straight_to_the_cockpit(sign_in):
    email = _address()
    client = _client(sign_in, email)
    client.get("/pending")
    _set(email, access.APPROVED)
    assert client.get("/").status_code == 200
    assert client.get("/pending").headers["location"] == "/"


def test_a_banned_professor_sees_the_request_sent_page_again(sign_in):
    email = _address()
    client = _client(sign_in, email)
    client.get("/pending")
    _set(email, access.BANNED)
    assert client.get("/").headers["location"] == "/pending"
    assert "already in review" in client.get("/pending").text


def test_the_owner_is_never_held_for_review(sign_in):
    client = _client(sign_in, OWNER)
    assert client.get("/").status_code == 200
    assert _row(OWNER).access != access.BANNED


# ── the rules behind the buttons ──────────────────────────────────────────────
def test_only_the_listed_transitions_are_allowed_and_each_is_audited():
    email = _address()
    with Session(engine) as sess:
        prof = Professor(email=email, access=access.PENDING)
        sess.add(prof)
        sess.commit()
        with pytest.raises(ValueError):
            access.change(sess, prof, "unban", actor=OWNER)
        assert access.change(sess, prof, "approve", actor=OWNER) == access.APPROVED
        assert access.change(sess, prof, "ban", actor=OWNER) == access.BANNED
        assert access.change(sess, prof, "unban", actor=OWNER) == access.APPROVED
        sess.commit()
        rows = sess.exec(select(AuditLog).where(AuditLog.target == f"professor:{prof.id}")).all()
    assert [r.action for r in rows] == ["access.approve", "access.ban", "access.unban"]
    assert all(r.dry_run is False and r.actor == OWNER for r in rows)
    assert json.loads(rows[1].detail_json) == {"from": "approved", "to": "banned"}


def test_the_owner_cannot_be_banned():
    with Session(engine) as sess:
        owner = sess.exec(select(Professor).where(Professor.email == OWNER)).first() or Professor(email=OWNER)
        with pytest.raises(ValueError):
            access.change(sess, owner, "ban", actor=OWNER)


def test_added_usage_raises_what_is_available_and_only_listed_amounts_are_accepted(monkeypatch):
    monkeypatch.setattr(settings, "usage_enforce", True)
    email = _address()
    with Session(engine) as sess:
        prof = Professor(email=email, access=access.APPROVED)
        sess.add(prof)
        metering.record(sess, email, "course_backup", requests=0,
                        seconds=(1.0 / metering.USD_PER_SECOND))
        sess.commit()
        assert metering.credit(sess, email)["state"] == "empty"
        with pytest.raises(ValueError):
            access.grant(sess, prof, 100_000_000, actor=OWNER)
        access.grant(sess, prof, 1_000_000, actor=OWNER)
        sess.commit()
        after = metering.credit(sess, email)
        assert after["grant_micro_usd"] == 2_000_000 and after["state"] == "ok"
        assert sess.exec(select(AuditLog).where(AuditLog.action == "usage.granted",
                                                AuditLog.target == f"professor:{prof.id}")).one().dry_run is False


# ── the admin panel ───────────────────────────────────────────────────────────
def _unlocked_owner(sign_in, monkeypatch):
    monkeypatch.setattr(settings, "admin_panel_password_hash", admin_password.hash_password(PASSWORD))
    client = _client(sign_in, OWNER)
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/admin").text)[1]
    assert client.post("/admin/unlock", data={"csrf": csrf, "password": PASSWORD}).status_code == 303
    return client, csrf


def test_too_many_wrong_passwords_get_an_answer_at_once(sign_in, monkeypatch):
    import time

    from musai.web import routes_admin

    monkeypatch.setattr(routes_admin, "_FAILED_UNLOCK", "admin.unlock_failed_in_this_test")  # other tests unlock too
    client, csrf = _unlocked_owner(sign_in, monkeypatch)
    started = time.monotonic()
    said = [client.post("/admin/unlock", data={"csrf": csrf, "password": "wrong"}).status_code
            for _ in range(routes_admin._FAILURE_LIMIT + 1)]
    assert said == [403] * routes_admin._FAILURE_LIMIT + [429] and time.monotonic() - started < 15
    monkeypatch.setattr(settings, "admin_panel_password_hash", "")
    assert client.post("/admin/unlock", data={"csrf": csrf, "password": "x"}).status_code == 503


def test_the_owner_accepts_a_request_from_the_requests_tab(sign_in, monkeypatch):
    email = _address()
    _client(sign_in, email).get("/pending")
    owner, csrf = _unlocked_owner(sign_in, monkeypatch)
    page = owner.get("/admin?tab=requests").text
    assert email in page and "Accept" in page
    prof_id = _row(email).id
    assert owner.post(f"/admin/people/{prof_id}/access",
                      data={"csrf": "forged", "action": "approve"}).status_code == 403
    done = owner.post(f"/admin/people/{prof_id}/access", data={"csrf": csrf, "action": "approve"})
    assert done.status_code == 303 and "done=approve" in done.headers["location"]
    assert _row(email).access == access.APPROVED
    assert email not in owner.get("/admin?tab=requests").text


def test_the_people_tab_filters_and_adds_usage_after_confirming(sign_in, monkeypatch):
    email = _address()
    _client(sign_in, email).get("/pending")
    _set(email, access.APPROVED)
    owner, csrf = _unlocked_owner(sign_in, monkeypatch)
    page = owner.get(f"/admin?tab=people&q={email.split('@')[0]}&sort=available&order=desc").text
    assert email in page and OWNER not in page.split("<tbody>", 1)[1]
    assert f'id="grant-{_row(email).id}"' in page and "Add usage for" in page
    prof_id = _row(email).id
    assert owner.post(f"/admin/people/{prof_id}/grant", data={"csrf": csrf, "amount": "123"}).status_code == 400
    assert owner.post(f"/admin/people/{prof_id}/grant",
                      data={"csrf": csrf, "amount": "2000000"}).status_code == 303
    with Session(engine) as sess:
        grants = sess.exec(select(UsageGrant).where(UsageGrant.actor == email)).all()
    assert [(g.micro_usd, g.granted_by) for g in grants] == [(2_000_000, OWNER)]


def test_a_professor_cannot_use_the_admin_actions(sign_in):
    email = _address()
    client = _client(sign_in, email)
    client.get("/pending")
    _set(email, access.APPROVED)
    assert client.post(f"/admin/people/{_row(email).id}/grant",
                       data={"csrf": "x", "amount": "1000000"}).status_code == 404


def test_actions_need_the_panel_unlocked(sign_in, monkeypatch):
    monkeypatch.setattr(settings, "admin_panel_password_hash", admin_password.hash_password(PASSWORD))
    owner = _client(sign_in, OWNER)
    csrf = re.search(r'name="csrf" value="([^"]+)"', owner.get("/admin").text)[1]
    email = _address()
    with Session(engine) as sess:
        sess.add(Professor(email=email, access=access.PENDING))
        sess.commit()
    assert owner.post(f"/admin/people/{_row(email).id}/access",
                      data={"csrf": csrf, "action": "approve"}).status_code == 403
    assert _row(email).access == access.PENDING


@pytest.mark.parametrize("remember, open_after", ((None, False), ("yes", True)))
def test_the_owner_can_keep_admin_open_for_a_day_and_no_longer(sign_in, monkeypatch, remember, open_after):
    from musai.web import routes_admin

    client, csrf = _unlocked_owner(sign_in, monkeypatch)
    start = routes_admin.time()
    client.post("/admin/unlock", data={"csrf": csrf, "password": PASSWORD, **({"remember": remember} if remember else {})})
    is_open = lambda: "/admin/unlock" not in client.get("/admin").text
    assert is_open()
    monkeypatch.setattr(routes_admin, "time", lambda: start + 23 * 3600)
    assert is_open() is open_after
    monkeypatch.setattr(routes_admin, "time", lambda: start + 25 * 3600)
    assert not is_open()
    monkeypatch.setattr(routes_admin, "time", lambda: start)
    client.post("/admin/lock", data={"csrf": csrf})
    assert not is_open()  # "Lock admin panel" ends it at once
