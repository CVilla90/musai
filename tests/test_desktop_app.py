"""The desktop app's own parts: its lock, secrets, choices, pages, and deleting its data."""

import json
import socket
import os
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from musai import paths
from musai.config import settings
from musai.desktop import database, identity, keys, preferences, server, win
from tests.test_run_modes import start


@pytest.fixture
def credentials(monkeypatch):
    """Credential Manager, kept in memory: a test never touches the real one."""
    kept = {}
    monkeypatch.setitem(sys.modules, "keyring", types.SimpleNamespace(
        get_password=lambda service, name: kept.get((service, name)),
        set_password=lambda service, name, value: kept.__setitem__((service, name), value),
        delete_password=lambda service, name: kept.pop((service, name))))
    for name in ("credential_key", "gemini_api_key", "session_secret"):
        monkeypatch.setattr(settings, name, "")
    return kept


# ── the lock ─────────────────────────────────────────────────────────────────

@pytest.fixture
def locked(monkeypatch):
    monkeypatch.setattr(settings, "session_secret", "for-this-test-only")
    monkeypatch.setattr(identity, "current", lambda: {"email": "professor@uach.mx", "name": "Ana Núñez"})
    app = FastAPI()
    from musai.web.auth import SESSION_COOKIE

    app.add_middleware(SessionMiddleware, secret_key="for-this-test-only", session_cookie=SESSION_COOKIE)

    @app.get("/")
    def home(request: Request):
        return request.session.get("user")

    return lambda host="127.0.0.1:5000": TestClient(server.Lock(app, "right-key", 5000), base_url=f"http://{host}")


def test_only_the_window_with_this_starts_key_gets_in_and_arrives_signed_in(locked):
    client = locked()
    assert client.get("/").status_code == 403
    for wrong in ("", "?k=", "?k=wrong", "?k=right-key2", "?key=right-key", "?k=%C3%B1"):
        assert client.get(f"/desktop/open{wrong}").status_code == 403
    assert client.get("/", headers={"cookie": "musai_launch=ñ".encode("latin1")}).status_code == 403
    opened = client.get("/desktop/open?k=right-key", follow_redirects=False)
    assert opened.status_code == 303 and opened.headers["location"] == "/"
    assert all("httponly" in cookie.lower() for cookie in opened.headers.get_list("set-cookie"))
    who = client.get("/").json()
    assert who["email"] == "professor@uach.mx" and who["name"] == "Ana Núñez" and who["is_admin"] is False


@pytest.mark.parametrize("host", ("localhost:5000", "evil.example:5000", "127.0.0.1:5001", "127.0.0.1"))
def test_another_name_for_this_computer_is_refused_even_with_the_key(locked, host):
    client = locked(host)
    assert client.get("/desktop/open?k=right-key").status_code == 421
    assert client.get("/", headers={"cookie": "musai_launch=right-key"}).status_code == 421


def test_the_port_is_remembered_and_replaced_when_taken(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "DATA", tmp_path)
    first = server.open_port()
    port = first.getsockname()[1]
    assert first.getsockname()[0] == "127.0.0.1"
    second = server.open_port()  # the remembered one is busy
    assert second.getsockname()[1] != port
    first.close(), second.close()
    again = server.open_port()
    assert again.getsockname()[1] == int((tmp_path / "port.txt").read_text())
    again.close()
    for damaged in ("", "abc", "99999999"):
        (tmp_path / "port.txt").write_text(damaged)
        server.open_port().close()
        assert 0 < int((tmp_path / "port.txt").read_text()) < 65536


def test_an_installed_app_ignores_the_developers_sign_in(monkeypatch):
    monkeypatch.setenv("MUSAI_DESKTOP_EMAIL", " Professor@UACH.mx ")
    assert identity.current()["email"] == "professor@uach.mx"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert identity.current() is None


# ── secrets and choices ──────────────────────────────────────────────────────

def test_the_vault_key_is_made_once_and_kept_by_windows(credentials):
    keys.load()
    made, session = settings.credential_key, settings.session_secret
    assert made and session and credentials == {(keys.SERVICE, keys.VAULT): made}
    keys.load()
    assert settings.credential_key == made and settings.session_secret != session
    assert keys.save_gemini("a-key") and settings.gemini_api_key == "a-key"
    keys.forget_all()
    assert credentials == {}


def test_a_vault_key_windows_would_not_save_is_not_used(credentials, monkeypatch):
    def refuse(*_):
        raise OSError("policy")

    monkeypatch.setattr(sys.modules["keyring"], "set_password", refuse)
    keys.load()
    assert settings.credential_key == "" and settings.session_secret
    assert keys.save_gemini("a-key") is False and settings.gemini_api_key == ""


def test_choices_start_safe_and_survive_a_damaged_row():
    from sqlmodel import Session

    from musai.db import engine
    from musai.models import AppSetting

    try:
        assert preferences.read() == preferences.DEFAULTS and preferences.DEFAULTS["ask"] is True
        assert preferences.save(ask=False, unknown=1) == {**preferences.DEFAULTS, "ask": False}
        for damaged in ("not json", "[]", '{"ask": "no"}'):
            with Session(engine) as sess:
                row = sess.get(AppSetting, preferences.KEY)
                row.value = damaged
                sess.add(row)
                sess.commit()
            assert preferences.read() == preferences.DEFAULTS
    finally:
        with Session(engine) as sess:
            sess.delete(sess.get(AppSetting, preferences.KEY))
            sess.commit()


# ── Windows ──────────────────────────────────────────────────────────────────

@pytest.mark.skipif(not win.WINDOWS, reason="Windows only")
def test_opening_it_again_shows_the_open_one_or_waits_for_the_one_closing():
    """The owner, December 22: after Quit, the first click on the icon did nothing."""
    name = f"MUSAI-pytest-{os.getpid()}"  # one for the whole computer, so not shared by two test runs
    first = win.SingleInstance(name)
    assert first.first and first.asked_to_show(0) is False
    with ThreadPoolExecutor(1) as other:  # Windows ties the lock to a thread, as to another program's
        second = other.submit(win.SingleInstance, name).result()
        assert not second.first
        answer = other.submit(second.show_the_other, 5)
        assert first.asked_to_show(2) is True
        first.shown()
        assert answer.result() is True and not second.first
        answer = other.submit(second.show_the_other, 10)  # it is closing: nobody answers
        time.sleep(.6)
        assert not answer.done()
        first.close()
        assert answer.result() is False and second.first
        other.submit(second.close).result()


@pytest.mark.skipif(not win.WINDOWS, reason="Windows only")
def test_the_windows_calls_answer(monkeypatch, tmp_path):
    assert win.free_memory_mb() > 0
    win.keep_awake(True), win.keep_awake(False)
    # Starting with Windows, under a test name, as an installed app whose launcher is one folder up.
    monkeypatch.setattr(win, "RUN_NAME", "MUS+AI pytest")
    assert win.startup_command() is None and win.start_with_windows(True) is False
    (tmp_path / "current").mkdir()
    (tmp_path / "MUS+AI.exe").touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "current" / "MUSAI.exe"))
    assert win.startup_command() == f'"{tmp_path / "MUS+AI.exe"}" --background'
    try:
        assert win.start_with_windows(True) is True
    finally:
        assert win.start_with_windows(False) is False
    assert win.start_with_windows(False) is False  # already off


@pytest.mark.parametrize("pixels,dpi", (((0, 0, 1920, 1152), 144), ((0, 0, 1920, 1020), 120), ((0, 0, 1366, 728), 96),
                                        ((60, 0, 1366, 768), 96), ((0, 0, 3840, 2064), 192), ((0, 0, 1280, 672), 144)))
def test_both_windows_fit_on_a_laptop_at_any_zoom(monkeypatch, pixels, dpi):
    """The window library multiplies what it is given by the zoom; the result has to be on the screen."""
    window = pytest.importorskip("musai.desktop.window")
    monkeypatch.setattr(win, "desk", lambda: win._in_window_units(*pixels, dpi))
    zoom, (left, top, right, bottom) = dpi / 96, pixels
    width, height = window._size()
    assert width * zoom <= right - left and height * zoom <= bottom - top and width > 700
    place = window._corner(440, 380)
    assert left <= place["x"] * zoom and (place["x"] + 440) * zoom <= right
    assert top <= place["y"] * zoom and (place["y"] + 380) * zoom <= bottom


@pytest.mark.skipif(not win.WINDOWS, reason="Windows only")
def test_windows_says_how_big_the_main_screen_is():
    _, _, width, height = win.desk()
    assert width > 600 and height > 400


# ── deleting ─────────────────────────────────────────────────────────────────

def test_deleting_removes_what_the_app_made_and_nothing_else(tmp_path):
    window = pytest.importorskip("musai.desktop.window")
    for name in ("musai.db", "musai.db-wal", "port.txt", "delete-me", "my thesis.docx"):
        (tmp_path / name).write_text("x")
    for name in ("database_copies", "course_backups", "window", "My photos"):
        (tmp_path / name / "inside").mkdir(parents=True)
        (tmp_path / name / "inside" / "file").write_text("x")
    assert window.finish_deleting(tmp_path, seconds=1) is True
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["My photos", "my thesis.docx"]


@pytest.mark.skipif(not win.WINDOWS, reason="only Windows locks open files")
def test_a_locked_file_leaves_the_mark_for_the_next_start(tmp_path):
    window = pytest.importorskip("musai.desktop.window")
    (tmp_path / "delete-me").touch()
    (tmp_path / "window").mkdir()
    with open(tmp_path / "window" / "busy", "w"):
        assert window.finish_deleting(tmp_path, seconds=0) is False
    assert (tmp_path / "delete-me").exists()
    assert window.finish_deleting(tmp_path, seconds=1) is True and list(tmp_path.iterdir()) == []


def test_an_old_mark_never_deletes_what_came_after(tmp_path):
    """A locked log used to keep the mark, and the start after next deleted the professor's new courses."""
    window = pytest.importorskip("musai.desktop.window")
    (tmp_path / "delete-me").touch()
    (tmp_path / "musai.db").write_text("old")
    assert window.forget_deleting(tmp_path) is False and (tmp_path / "delete-me").exists()  # not deleted yet: try again
    (tmp_path / "musai.db").unlink()
    (tmp_path / "logs").mkdir()  # only something like a log is left
    assert window.forget_deleting(tmp_path) is True and not (tmp_path / "delete-me").exists()


def test_every_folder_the_app_saves_in_is_deleted_too():
    window = pytest.importorskip("musai.desktop.window")
    from pathlib import Path

    from musai.desktop import checkup

    saved = [value for name, value in vars(paths).items() if name.isupper() and isinstance(value, Path)
             and name not in ("DATA", "PROGRAM") and paths.DATA in value.parents] + [checkup.BROWSERS]
    assert len(saved) > 6
    for folder in saved:
        assert any(Path(folder.relative_to(paths.DATA).parts[0]).match(name) for name in window.OURS), folder


def test_admin_has_one_window_and_quitting_closes_it(monkeypatch):
    window = pytest.importorskip("musai.desktop.window")
    made, did, worn = [], [], []

    class Closed(list):
        __iadd__ = lambda self, handler: (self.append(handler), self)[1]

    def create(title, address="", **_):
        name = "admin" if "Admin" in title else "main"
        made.append((name, address))
        return types.SimpleNamespace(
            events=types.SimpleNamespace(closing=Closed(), closed=Closed(), before_show=Closed(), loaded=Closed()),
            evaluate_js=lambda script: pytest.fail("the page that asked waits for the answer") if name == "main" else worn.append(script), show=lambda: did.append(f"show {name}"),
            restore=lambda: None, load_url=lambda url: did.append(f"load {url}"), destroy=lambda: did.append(f"close {name}"))

    monkeypatch.setattr(window.webview, "create_window", create)
    app = window.App(None)
    app.open_admin("one")
    app.open_admin("two", "campus")
    assert made == [("main", ""), ("admin", "one")] and did == ["load two", "show admin"]
    app.admin.events.loaded[0]()  # it opens in the app's theme (the owner, December 23, 2026)
    app.admin.events.loaded[0]()  # another page of Admin: a theme chosen there stays
    assert len(worn) == 1 and worn[0].endswith('("campus")')
    app.open_admin("two again", "<b>")  # nothing but a theme goes into the server's page
    app.admin.events.loaded[0]()
    assert len(worn) == 1
    did.clear()
    app.admin.events.closed[0]()  # the owner closed it
    app.open_admin("three")
    assert made[-1] == ("admin", "three")

    did.clear()
    app.close_admin()  # signing out of the app
    app.admin.events.closed[0]()
    app.close_admin()
    assert did == ["close admin"]
    app.open_admin("four")

    did.clear()
    monkeypatch.setattr(app, "_working", lambda: False)
    monkeypatch.setattr(window.threading, "Thread", lambda target, **_: types.SimpleNamespace(start=target))
    app.quit()
    assert did == ["close admin", "close main"]


def test_the_microphone_is_only_for_the_apps_own_pages():
    window = pytest.importorskip("musai.desktop.window")

    class Handlers(list):
        __iadd__ = lambda self, handler: (self.append(handler), self)[1]

    class State:
        Allow = "allow"

    started = types.SimpleNamespace(CoreWebView2InitializationCompleted=Handlers())
    core = types.SimpleNamespace(PermissionRequested=Handlers())
    app = object.__new__(window.App)
    app.main, app.server = types.SimpleNamespace(native=types.SimpleNamespace(webview=started)), None
    app._allow_microphone()
    started.CoreWebView2InitializationCompleted[0](types.SimpleNamespace(CoreWebView2=core), types.SimpleNamespace(IsSuccess=True))

    def asks(address, kind="Microphone"):
        request = types.SimpleNamespace(PermissionKind=kind, Uri=address, State=State())
        core.PermissionRequested[0](None, request)
        return request.State == "allow"

    assert not asks("http://127.0.0.1:5000/")  # before the program is up
    app.server = types.SimpleNamespace(address="http://127.0.0.1:5000")
    assert asks("http://127.0.0.1:5000/")
    assert not any((asks("http://127.0.0.1:50001/"), asks("https://example.com/"), asks("http://127.0.0.1:5000/", "Camera")))


def test_an_open_app_lets_windows_shut_down(monkeypatch):
    window = pytest.importorskip("musai.desktop.window")
    app, handlers = object.__new__(window.App), []

    class Form:
        @property
        def FormClosing(self):
            return self

        @FormClosing.setter
        def FormClosing(self, _): ...

        def __iadd__(self, handler):
            handlers.append(handler)
            return self
    app.main = types.SimpleNamespace(native=Form())
    app._let_windows_shut_down()
    for reason, stays_open in (("WindowsShutDown", False), ("UserClosing", True)):
        event = types.SimpleNamespace(CloseReason=reason, Cancel=True)  # the app hides its window instead of closing it
        handlers[0](None, event)
        assert event.Cancel is stays_open


def test_problems_before_the_language_is_known_are_said_in_both(monkeypatch):
    window = pytest.importorskip("musai.desktop.window")
    text = ("MUS+AI's data on this computer was saved by a newer version. "
            "Install the latest version to open it.")
    spanish, english = window.both(text)
    assert english == text and spanish != text
    assert "&lt;b&gt;" in window._page("<b>")


# ── the pages, in a real desktop-mode process ────────────────────────────────

PAGES = r'''
import json, sys, types
from datetime import datetime
kept = {}
sys.modules["keyring"] = types.SimpleNamespace(get_password=lambda s, n: kept.get(n),
    set_password=lambda s, n, v: kept.__setitem__(n, v), delete_password=lambda s, n: kept.pop(n))
from musai.config import settings
from musai.desktop import checkup, control, keys, preferences, server
keys.load()
from fastapi.testclient import TestClient
from musai import jobs
from musai.desktop.scheduler import GRADE, LATE, Task
from musai.web.app import app
out, calls = {}, []
checkup.browser = lambda: {"ok": False}
checkup.internet = lambda hosts: calls.append(hosts) or {"ok": False, "silent": ["virtual.example"], "all": False}
checkup.disk = lambda: {"ok": True, "free_gb": 12.5}
checkup.download_browser = lambda job: __import__("time").sleep(.5) or {"ok": False, "error": "The browser could not be downloaded. Check your connection and try again."}
tasks = [Task(GRADE, 7, "1-A · INGLES I", "Parcial <1>", datetime(2026, 12, 21, 14), 6, True, (6, 18)),
         Task(LATE, 8, "1-A · INGLES I", "Essay", datetime(2026, 12, 21, 20))]
with TestClient(server.Lock(app, "key", 80), base_url="http://127.0.0.1:80", headers={"host": "127.0.0.1:80"}) as client:
    def get(path): return client.get(path, follow_redirects=False)
    def post(path, **data):
        answer = client.post(path, data=data, follow_redirects=False)
        return [answer.status_code, answer.headers.get("location", "")]
    out["door"] = client.get("/desktop/open?k=key", follow_redirects=False).status_code
    out["first"] = get("/").headers.get("location")
    out["checkup"] = get("/desktop/checkup").status_code
    out["then"] = get("/").status_code
    out["checks"] = {name: get(f"/desktop/checkup/{name}").text for name in ("browser", "internet", "disk")}
    out["unknown"] = get("/desktop/checkup/__class__").status_code
    out["hosts"] = calls[0]
    import re, time
    job = re.search(r"/desktop/browser/(\d+)", client.post("/desktop/browser").text)
    out["downloading"] = bool(job)
    for _ in range(100):
        page = client.get(f"/desktop/browser/{job[1]}").text if job else ""
        if "hx-get" not in page: break
        time.sleep(.05)
    out["download_failed"] = page
    out["quiet_home"] = "desktop-tasks" in get("/").text
    control.scheduler = types.SimpleNamespace(waiting=lambda: tasks, look_now=lambda: calls.append("look"),
        start_now=lambda seen: calls.append(seen), later=lambda: calls.append("later"))
    calls.clear()
    out["home"], out["ask"] = get("/").text, get("/desktop/ask").text
    out["answers"] = [post("/desktop/ask", intent="start", task=["grade:7", "late:8"]), post("/desktop/ask", intent="later"),
                      post("/desktop/ask"), post("/desktop/ask", intent="start", back="home", task="grade:7")]
    out["asked"] = list(calls)
    out["settings"] = get("/settings?tab=computer").text
    out["leaving_warns"] = "work-hold" in out["settings"] or "beforeunload" in out["settings"]
    out["saved"] = [post("/desktop/settings", dont_ask="yes"), preferences.read()["ask"],
                    post("/desktop/settings"), preferences.read()["ask"]]
    out["bad_keys"] = [post("/desktop/gemini-key", key=bad)[1] for bad in ("short", "x" * 30 + " y", "ñ" * 30)]
    out["key"] = [post("/desktop/gemini-key", key="A" * 39)[1], settings.gemini_api_key, "A" * 39 in kept.get(keys.GEMINI)]
    out["key_hidden"] = "A" * 39 not in get("/settings?tab=computer").text
    out["key_deleted"] = [post("/desktop/gemini-key", intent="delete")[1], keys.GEMINI in kept]
    control.quit_app = lambda **how: calls.append(how)
    calls.clear()
    out["unconfirmed"] = [post("/desktop/delete")[0], list(calls)]
    live = jobs.has_live_job
    jobs.has_live_job = lambda email: True
    out["busy"] = [post("/desktop/delete", confirm="yes")[0], list(calls)]
    jobs.has_live_job = live
    out["deleted"] = [post("/desktop/delete", confirm="yes")[0], list(calls)]
    out["google"] = get("/auth/login").status_code
out["other_tab"] = TestClient(app, base_url="http://127.0.0.1").get("/desktop/ask", follow_redirects=False).status_code
print(json.dumps(out))
'''


def test_the_desktop_pages(tmp_path):
    seen = start("desktop", PAGES, tmp_path, MUSAI_DATA_DIR=str(tmp_path / "data"), MUSAI_DESKTOP_EMAIL="professor@uach.mx")
    assert (seen["door"], seen["first"], seen["checkup"], seen["then"]) == (303, "/desktop/checkup", 200, 200)
    assert "Download the browser" in seen["checks"]["browser"]
    assert "virtual.example" in seen["checks"]["internet"] and "12.5 GB free" in seen["checks"]["disk"]
    assert seen["unknown"] == 404 and seen["google"] == 404 and seen["hosts"]
    assert seen["downloading"] and "could not be downloaded" in seen["download_failed"]
    assert seen["quiet_home"] is False
    for page in (seen["home"], seen["ask"]):
        assert 'value="grade:7"' in page and "About 6 to 18 min" in page and "Then saves the grades in SEGA" in page
        assert "Parcial &lt;1&gt;" in page and "Less than a minute" in page
    assert seen["answers"] == [[303, "/desktop/ask/done"]] * 3 + [[303, "/"]]
    assert seen["asked"] == [["grade:7", "late:8"], "later", "later", ["grade:7"]]  # no answer means later
    assert "ask for confirmation on scheduled tasks" in seen["settings"]
    assert seen["leaving_warns"] is False  # work goes on whichever page is open
    assert seen["saved"][1::2] == [False, True] and all("notice" in saved[1] for saved in seen["saved"][::2])
    assert all("error" in address for address in seen["bad_keys"])
    assert "notice" in seen["key"][0] and seen["key"][1] == "A" * 39 and seen["key_hidden"]
    assert "notice" in seen["key_deleted"][0] and seen["key_deleted"][1] is False
    assert seen["unconfirmed"] == [303, []] and seen["busy"] == [303, []]
    assert seen["deleted"] == [200, [{"delete": True}]]
    assert seen["other_tab"] != 200
