"""Signing in to the desktop app through the cloud: the whole trip, with only Google pretended."""

import json
import ssl
import sys
import time
import types

import pytest

from musai.config import settings
from musai.desktop import account, identity, keys
from tests.test_run_modes import start

TRIP = '''
import json, sys, threading, time, types, webbrowser
from datetime import datetime, timedelta
kept = {}
sys.modules["keyring"] = types.SimpleNamespace(get_password=lambda s, n: kept.get(n),
    set_password=lambda s, n, v: kept.__setitem__(n, v), delete_password=lambda s, n: kept.pop(n))
import httpx, uvicorn
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select
from musai import access
from musai.config import settings
from musai.db import engine
from musai.desktop import account, identity, keys, updates
from musai.models import AuditLog, DesktopDevice, Professor
from musai.web import auth
from musai.web.app import app

class Google:
    who, asked = {"email": "ana.nunez@uach.mx", "email_verified": True, "name": "Ana Núñez", "picture": "https://p/x"}, []
    async def authorize_redirect(self, request, back, **choices):
        self.asked.append(choices); return RedirectResponse(back)
    async def authorize_access_token(self, request): return {"userinfo": self.who}
google = Google(); auth.oauth = types.SimpleNamespace(google=google)
server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started: time.sleep(.02)
settings.cloud_url = "http://127.0.0.1:%d" % server.servers[0].sockets[0].getsockname()[1]
pages, addresses = [], []
def browser(address):
    addresses.append(address)
    def visit():
        with httpx.Client(follow_redirects=True, timeout=10) as c:
            r = c.get(address); pages.append([r.status_code, str(r.url.host), r.url.path, r.text])
            pages[-1].append(c.get(settings.cloud_url + "/auth/me").json()["authenticated"])
    threading.Thread(target=visit).start(); return True
webbrowser.open = browser
looked = []; updates.begin = lambda: looked.append([account.status(), account.progress()["step"], "release" in account.told()])
def trip():
    account.begin(); until = time.time() + 15
    while account.progress()["step"] in ("browser", "cloud") and time.time() < until: time.sleep(.02)
    time.sleep(.2)
    return [account.progress()["step"], account.status()]
def person(action):
    with Session(engine) as sess:
        access.change(sess, sess.exec(select(Professor).where(Professor.email == "ana.nunez@uach.mx")).one(), action, actor="owner"); sess.commit()
out = {"trip": trip(), "page": pages[-1][:3] + [pages[-1][4]], "said": pages[-1][3], "asked": google.asked, "nobody_yet": identity.current()}
person("approve"); out["approved"] = [account.check_in(), identity.current()]
code = [part for part in addresses[0].split("&") if part.startswith("state=")][0][6:]
with Session(engine) as sess:
    devices = sess.exec(select(DesktopDevice)).all()
    key = json.loads(kept["account"])["key"]
    out["kept_in_cloud"] = [len(devices), devices[0].code_hash, devices[0].secret_hash not in (None, key), bool(devices[0].app_version)]
    out["audited"] = [row.action for row in sess.exec(select(AuditLog))].count("app.signed_in")
person("ban"); out["banned"] = [account.check_in(), identity.current()]
person("unban"); account.check_in()
# a code is good once, with its own verifier, for two minutes
from musai.web import routes_app
def code_for(verifier, minutes=1):
    with Session(engine) as sess:
        sess.add(DesktopDevice(professor_id=devices[0].professor_id, code_hash=routes_app.digest(verifier + "c"),
                 challenge=routes_app.challenge_of(verifier), code_expires_at=datetime.utcnow() + timedelta(minutes=minutes))); sess.commit()
    return verifier + "c"
post = lambda path, body, **headers: httpx.post(settings.cloud_url + path, json=body, headers=headers).status_code
devices = [types.SimpleNamespace(professor_id=1)]
first, second, third = code_for("a" * 50), code_for("b" * 50), code_for("d" * 50, -1)
out["codes"] = [post("/app/token", {"code": first, "verifier": "a" * 50}), post("/app/token", {"code": first, "verifier": "a" * 50}),
                post("/app/token", {"code": second, "verifier": "x" * 50}), post("/app/token", {"code": second, "verifier": "b" * 50}),
                post("/app/token", {"code": third, "verifier": "d" * 50}), post("/app/token", {"code": "", "verifier": ""})]
out["keys"] = [post("/app/checkin", {}, Authorization="Bearer " + bad) for bad in ("y" * 43, "x" * 43, "x")] + [post("/app/checkin", {})]
with Session(engine) as sess:
    device = sess.exec(select(DesktopDevice).where(DesktopDevice.secret_hash == routes_app.digest(key))).one()
    device.last_seen_at = datetime.utcnow() - timedelta(days=91); sess.add(device); sess.commit()
out["idle"] = post("/app/checkin", {}, Authorization="Bearer " + key)
out["idle_app"] = [account.check_in(), "account" in kept]
looked.clear(); out["again"] = trip(); out["looked"] = list(looked); key = json.loads(kept["account"])["key"]
with Session(engine) as sess:
    for name, owner in (("lost", 1), ("old", 1), ("colleague", 2)):
        sess.add(DesktopDevice(professor_id=owner, secret_hash=routes_app.digest(name[0] * 43), last_seen_at=datetime.utcnow()))
    sess.commit()
out["others"] = [post("/app/signout-others", {}, Authorization="Bearer " + "q" * 43), account.sign_out_others(), account.sign_out_others(),
                 post("/app/checkin", {}, Authorization="Bearer " + "l" * 43), post("/app/checkin", {}, Authorization="Bearer " + key)]
with Session(engine) as sess:
    out["colleague"] = sess.exec(select(DesktopDevice).where(DesktopDevice.professor_id == 2)).one().revoked_at is None
account.sign_out(); time.sleep(.6)
out["signed_out"] = [account.status(), "account" in kept, post("/app/checkin", {}, Authorization="Bearer " + key)]
google.who = {"email": "a123456@uach.mx", "email_verified": True}
account.WAIT_FOR_BROWSER = 1.2; out["student"] = trip() + [pages[-1][2], "student" in pages[-1][3].lower()]
bad = lambda **q: httpx.get(settings.cloud_url + "/app/signin", params={"port": 5000, "state": "s" * 43, "challenge": "c" * 43, **q}).status_code
out["bad_links"] = [bad(port=80), bad(port=70000), bad(state="x"), bad(challenge="<b>"), bad()]
late = httpx.Client(follow_redirects=True)
class Slow(Google):
    who = {"email": "new.person@uach.mx", "email_verified": True, "name": "New"}
    async def authorize_redirect(self, request, back, **choices):
        request.session["app_signin"]["at"] -= routes_app.SIGN_IN_LIMIT + 1; return RedirectResponse(back)
auth.oauth.google = Slow()
r = late.get(settings.cloud_url + "/app/signin", params={"port": 5000, "state": "s" * 43, "challenge": "c" * 43, "lang": "es"})
out["late"] = [str(r.url).split("?")[1], "tardó demasiado" in r.text, "regresa a ella" in r.text or "app" in r.text, late.get(settings.cloud_url + "/auth/me").json()["authenticated"]]
Slow.who = {"email": "a123456@uach.mx", "email_verified": True}
r = late.get(settings.cloud_url + "/app/signin", params={"port": 5000, "state": "s" * 43, "challenge": "c" * 43})
out["refused"] = [str(r.url).split("?")[1], "a123456@uach.mx" in r.text, "a123456" in late.get(str(r.url)).text]
big = b'{"code":"x","verifier":"y","version":[' + b"[]," * 700_000 + b"[]]}"
def pieces():
    for start in range(0, len(big), 65536): yield big[start:start + 65536]
out["big"] = [httpx.post(settings.cloud_url + "/app/token", content=body).status_code for body in (big, pieces())]
def broken(*a): raise ValueError("no")
right = routes_app._write_down; routes_app._write_down = broken
auth.oauth.google = google; google.who = Google.who; account.WAIT_FOR_BROWSER = 20; out["bad_report"] = trip() + [account.check_in()]; routes_app._write_down = right
out["finish_alone"] = httpx.get(settings.cloud_url + "/app/signin/finish").headers["location"]
print(json.dumps(out))
'''


def test_the_whole_sign_in(tmp_path):
    seen = start("cloud", TRIP, tmp_path, DATABASE_URL="sqlite:///./cloud.db", SESSION_SECRET="s" * 40,
                 GOOGLE_CLIENT_ID="x", GOOGLE_CLIENT_SECRET="y", ADMIN_EMAIL="owner@uach.mx")
    assert seen["trip"] == ["done", "pending"] and seen["nobody_yet"] is None  # the owner approves first
    assert seen["page"] == [200, "127.0.0.1", "/signed-in", False]  # and no session stays on the website
    assert "Puedes cerrar esta página" in seen["said"] and "go back to MUS+AI" in seen["said"]
    assert seen["asked"][0]["prompt"] == "select_account" and seen["asked"][0]["hd"] == "uach.mx"
    assert seen["approved"] == ["ok", {"email": "ana.nunez@uach.mx", "name": "Ana Núñez", "picture": "https://p/x"}]
    assert seen["kept_in_cloud"] == [1, None, True, True] and seen["audited"] == 1
    assert seen["banned"] == ["pending", None]
    assert seen["codes"] == [200, 401, 401, 401, 401, 401] and seen["keys"] == [401] * 4
    assert seen["idle"] == 401 and seen["idle_app"] == ["signed_out", False]
    assert seen["again"] == ["done", "ok"] and seen["signed_out"] == ["signed_out", False, 401]
    assert seen["looked"] == [["ok", "cloud", True]]  # once, already signed in and knowing the published version
    # the idle one, the one that traded a good code, the lost and the old; then none are left. A colleague's stays.
    assert seen["others"] == [401, 4, 0, 401, 200] and seen["colleague"]
    assert seen["student"][:2] == ["failed", "signed_out"] and seen["student"][2:] == ["/", True]
    assert seen["bad_links"] == [400, 400, 400, 400, 303] and seen["finish_alone"] == "/?auth_error=oauth"
    assert seen["late"] == ["auth_error=late", True, True, False]
    assert seen["refused"] == ["auth_error=student", True, False]  # named once, and never in the address
    assert seen["big"] == [413, 413] and seen["bad_report"] == ["done", "ok", "ok"]


@pytest.fixture
def here(monkeypatch):
    kept = {}
    monkeypatch.setitem(sys.modules, "keyring", types.SimpleNamespace(
        get_password=lambda service, name: kept.get(name), set_password=lambda service, name, value: kept.__setitem__(name, value),
        delete_password=lambda service, name: kept.pop(name)))
    for name, value in (("_saved", None), ("_loaded", False), ("_attempt", None)):
        monkeypatch.setattr(account, name, value)
    monkeypatch.delenv("MUSAI_DESKTOP_EMAIL", raising=False)

    def known(**changes):
        kept[keys.ACCOUNT] = json.dumps({"key": "k", "checked": time.time(), "access": "approved", "email": "ana@uach.mx",
                                         "name": "Ana", "picture": "", **changes})
        account._loaded = False
    return types.SimpleNamespace(kept=kept, known=known)


def test_a_week_without_internet_and_no_more(here, monkeypatch):
    monkeypatch.setattr(settings, "cloud_url", "http://127.0.0.1:9")  # nobody answers there
    for days, expected in ((0, "ok"), (6.9, "ok"), (7.1, "offline"), (-2, "offline")):
        here.known(checked=time.time() - days * 86400)
        assert account.check_in() == expected and bool(identity.current()) is (expected == "ok")
    assert here.kept[keys.ACCOUNT]  # still signed in: the next check-in opens it again


def test_damaged_or_removed_memory_means_signed_out(here):
    assert account.status() == "signed_out"
    here.kept[keys.ACCOUNT], account._loaded = "{broken", False
    assert account.status() == "signed_out" and identity.current() is None


@pytest.fixture
def refusing(here, monkeypatch):
    """Windows Credential Manager refuses the next `times` reads."""
    monkeypatch.setattr(keys.time, "sleep", lambda _: None)
    real, state = sys.modules["keyring"].get_password, types.SimpleNamespace(times=0)

    def get(service, name):
        if state.times:
            state.times -= 1
            raise OSError("a policy")
        return real(service, name)
    monkeypatch.setattr(sys.modules["keyring"], "get_password", get)
    for name in ("credential_key", "gemini_api_key", "session_secret"):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    return state


def test_a_read_windows_refuses_never_costs_the_saved_passwords(here, refusing):
    keys.load()
    first = here.kept[keys.VAULT]
    refusing.times = 1  # once: asked again
    keys.load()
    assert settings.credential_key == first
    refusing.times = 99
    keys.load()
    assert settings.credential_key == "" and here.kept[keys.VAULT] == first  # nothing works, and nothing is lost
    refusing.times = 0
    keys.load()
    assert settings.credential_key == first


def test_a_sign_in_windows_refuses_to_read_is_asked_for_again(here, refusing):
    here.known()
    refusing.times = 3
    assert account.status() == "signed_out"
    assert account.status() == "ok"


def test_each_professor_has_their_own_gemini_key(here, refusing):
    here.kept[keys.GEMINI] = "an-old-key-without-a-name"
    here.known()
    keys.load()
    assert settings.gemini_api_key == "an-old-key-without-a-name"
    keys.save_gemini("anas-key")
    account.sign_out()
    assert settings.gemini_api_key == ""
    account._keep({"key": "k", "email": "mark@uach.mx", "access": "approved", "checked": time.time()})
    keys.use_gemini_of("mark@uach.mx")
    assert settings.gemini_api_key == ""
    keys.save_gemini("marks-key")
    keys.save_gemini("")
    assert json.loads(here.kept[keys.GEMINI]) == {"ana@uach.mx": "anas-key"}
    here.known()
    keys.load()
    assert settings.gemini_api_key == "anas-key"


def test_another_professor_is_asked_before_scheduled_work(monkeypatch, tmp_path):
    from sqlmodel import SQLModel, create_engine

    from musai.desktop import preferences

    engine = create_engine(f"sqlite:///{(tmp_path / 'x.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(preferences, "engine", engine)
    preferences.belong_to("ana@uach.mx")
    preferences.save(ask=False)
    preferences.belong_to("ana@uach.mx")
    assert preferences.read()["ask"] is False
    preferences.belong_to("mark@uach.mx")
    assert preferences.read()["ask"] is True
    engine.dispose()


def test_a_report_the_cloud_cannot_take_never_locks_anyone_out(here, monkeypatch):
    here.known(checked=time.time() - 8 * 86400)
    asked = []

    def cloud(path, body, *, key="", timeout=30):
        asked.append(sorted(body))
        return (500, {}) if "jobs" in body else (200, {"access": "approved", "email": "ana@uach.mx", "name": "Ana", "picture": ""})
    monkeypatch.setattr(account, "call", cloud)
    monkeypatch.setattr(account, "_report", lambda saved: {"jobs": [1]})
    assert account.status() == "offline" and account.check_in() == "ok"
    assert asked == [["jobs", "version"], ["version"]] and account.trouble() == ""


def test_the_reason_is_the_real_one(here, monkeypatch):
    import httpx

    here.known(access="pending")
    asked = []

    class Client:
        def __init__(self, **_): ...
        def __enter__(self): return self
        def __exit__(self, *_): ...
        def get(self, path): return asked[-1]("health")
        def post(self, path, **_): return asked[-1]("post")
    monkeypatch.setattr(httpx, "Client", Client)
    page = lambda status, body: httpx.Response(status, text=body, request=httpx.Request("GET", "https://x"))

    def broken(error, cause=None):
        def answer(_):
            raise error from cause
        return answer
    for answer, reason in ((lambda step: page(503, "")), account.SERVER), (broken(httpx.ConnectError("no")), account.INTERNET), \
            (broken(httpx.ConnectError("in the words of Windows"), ssl.SSLCertVerificationError()), account.CERTIFICATE), \
            (lambda step: page(200, "<html>Hotel wifi"), account.INTERNET), \
            (lambda step: page(200, "{}") if step == "health" else page(500, ""), account.SERVER):
        asked.append(answer)
        assert account.check_in() == "pending" and account.trouble() == account.WHY[reason]


def test_someone_waiting_is_checked_more_often(here):
    for access, waiting, expected in (("approved", 0, account.CHECK_EVERY), ("pending", 60, account.WAITING_EVERY), ("pending", 7200, 3600)):
        here.known(access=access)
        assert account._next_look(waiting) == expected


def test_a_sign_out_during_a_check_in_wins(here, monkeypatch):
    here.known()

    def slow(path, body, *, key="", timeout=30):
        if path == "/app/checkin":
            account.sign_out()
        return 200, {"access": "approved", "email": "ana@uach.mx", "name": "Ana", "picture": ""}
    monkeypatch.setattr(account, "call", slow)
    assert account.check_in() == "signed_out" and keys.ACCOUNT not in here.kept


PAGES = '''
import json, sys, time, types
kept = {}
sys.modules["keyring"] = types.SimpleNamespace(get_password=lambda s, n: kept.get(n),
    set_password=lambda s, n, v: kept.__setitem__(n, v), delete_password=lambda s, n: kept.pop(n))
from musai.desktop import account, database, keys
database.prepare(); keys.load()
from fastapi.testclient import TestClient
from musai.web.app import app
account.webbrowser.open = lambda address: True
account.call = lambda *a, **k: (_ for _ in ()).throw(account.Unreachable("no"))
def known(**changes):
    account._keep({"key": "k", "checked": time.time(), "access": "approved", "email": "ana@uach.mx", "name": "Ana", "picture": "", **changes})
with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as c:
    out = {"first": c.get("/").text, "gated": [c.get(p).status_code for p in ("/settings", "/desktop/ask", "/desktop/checkup")]}
    out["pressed"] = c.post("/desktop/signin").status_code; out["waiting"] = c.get("/").text
    out["progress"] = c.get("/desktop/signin/progress").json()
    account._attempt.cancel(); account._attempt = None
    known(access="pending"); out["pending"] = c.get("/").text; out["looks"] = c.get("/desktop/signin/status").json()
    account.check_in(); out["why"] = [c.get("/").text, c.get("/desktop/signin/status").json()["trouble"]]
    account._checking = 1; out["checking"] = c.get("/").text; account._checking = 0
    out["check"] = c.post("/desktop/signin/check").status_code
    out["pending_gated"] = c.get("/settings").status_code
    known(checked=1); out["offline"] = c.get("/").text
    known(); out["in"] = [c.get("/").headers.get("location"), c.get("/settings").status_code]
    known(access="banned"); out["lost"] = c.get("/settings").status_code
    known(); out["out"] = [c.get("/auth/logout").status_code, c.get("/settings").status_code, account.status()]
print(json.dumps(out))
'''


def test_the_apps_sign_in_pages(tmp_path):
    seen = start("desktop", PAGES, tmp_path, MUSAI_DATA_DIR=str(tmp_path / "data"))
    assert 'action="/desktop/signin"' in seen["first"] and "Sign in with Google" in seen["first"]
    assert "/auth/login" not in seen["first"] and "Install MUS+AI" not in seen["first"]
    assert seen["gated"] == [303] * 3 and seen["pressed"] == 303
    assert "Continue in your browser" in seen["waiting"] and seen["progress"] == {"step": "browser"}
    assert "in review" in seen["pending"] and "ana@uach.mx" in seen["pending"] and seen["check"] == 303
    assert seen["pending_gated"] == 303 and "could not check your account" in seen["offline"]
    assert seen["looks"] == {"status": "pending", "checking": False, "trouble": ""}
    assert "/desktop/signin/status" in seen["pending"] and "/desktop/signin/status" in seen["offline"]
    assert seen["why"][1] == account.WHY[account.INTERNET] and "server didn" in seen["why"][0]
    assert "Checking your account…" in seen["checking"] and "disabled" in seen["checking"]
    assert seen["in"] == ["/desktop/checkup", 200] and seen["lost"] == 303
    assert seen["out"] == [307, 303, "signed_out"]
