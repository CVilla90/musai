"""The installed app's updates: only the published files, never while working, and never in a loop."""

import hashlib
import json
import sys
import types
from contextlib import contextmanager

import pytest

from musai import paths, releases, switches
from musai.desktop import account, updates
from tests.test_run_modes import start

SHA = "a" * 64


def test_the_owners_line_names_a_version_and_its_files():
    assert releases.parse(f" 0.2.0 {SHA}\n") == ("0.2.0", SHA) and releases.parse(f"0.2.0-beta.1 {SHA}")[0] == "0.2.0-beta.1"
    for wrong in (None, "", "0.2.0", SHA, f"0.2 {SHA}", f"0.2.0 {SHA[1:]}", f"../0.2.0 {SHA}", f"0.2.0/../x {SHA}", f"0.2.0 {SHA} x"):
        assert releases.parse(wrong) is None and releases.installer(wrong) == ""
    assert releases.installer(f"0.2.0 {SHA}").endswith("/v0.2.0/MUSAI-win-Setup.exe")


@pytest.fixture
def world(monkeypatch, tmp_path):
    """An installed 0.1.0, a GitHub kept in memory, and Velopack's part played by a stand-in."""
    here = types.SimpleNamespace(github={}, asked=[], installed=[], broken_changes=False, pending=None, deltas=True, newer=True, version="0.1.0")

    def put(name, content):
        here.github[f"https://x/v0.2.0/{name}"] = content
        return {"FileName": name, "SHA256": hashlib.sha256(content).hexdigest().upper()}

    def publish(since="", **changed):
        named = [{"FileName": "MUSAI-old-full.nupkg", "SHA256": SHA, "Version": since, "Type": "Full"}] if since else []
        files = named + [put("MUSAI-0.2.0-full.nupkg", b"everything"), put("MUSAI-0.2.0-delta.nupkg", b"changes")]
        put(releases.FEED, json.dumps({"Assets": [{**file, **changed} for file in files]}).encode("utf-8-sig"))
        return "0.2.0 " + hashlib.sha256(here.github[f"https://x/v0.2.0/{releases.FEED}"]).hexdigest()

    here.publish = publish
    asset = lambda kind: types.SimpleNamespace(FileName=f"MUSAI-0.2.0-{kind}.nupkg", Version="0.2.0")

    class Manager:
        def __init__(self, folder):
            assert folder == str(tmp_path / "updates")

        def get_current_version(self):
            return here.version

        def check_for_updates(self):
            assert (tmp_path / "updates" / releases.FEED).is_file()
            return types.SimpleNamespace(TargetFullRelease=asset("full"), DeltasToTarget=[asset("delta")] if here.deltas else []) if here.newer else None

        def download_updates(self, found):
            if here.broken_changes and not (tmp_path / "updates" / "MUSAI-0.2.0-full.nupkg").is_file():
                raise RuntimeError("a step in between is missing")

        def wait_exit_then_apply_updates(self, found, **how):
            here.installed.append(how)

        def get_update_pending_restart(self):
            return here.pending

        def apply_updates_and_restart_with_args(self, waiting, arguments):
            here.installed.append(arguments)

    @contextmanager
    def stream(method, address, **_):
        here.asked.append(address.rsplit("/", 1)[1])
        content = here.github[address]
        yield types.SimpleNamespace(raise_for_status=lambda: None, iter_bytes=lambda size: iter([content[:4], content[4:]]))

    monkeypatch.setitem(sys.modules, "velopack", types.SimpleNamespace(UpdateManager=Manager))
    monkeypatch.setattr("httpx.stream", stream)
    monkeypatch.setattr(paths, "UPDATES", tmp_path / "updates")
    monkeypatch.setattr(updates, "installed", lambda: True)
    for name, value in (("_step", ""), ("_version", ""), ("_ready", None)):
        monkeypatch.setattr(updates, name, value)
    return here


def test_only_the_changes_are_downloaded_and_nothing_installs_by_itself(world):
    line = world.publish()
    assert updates.restart() is False  # nothing ready yet
    assert updates.look(line, "https://x") == "ready" and updates.now() == {"step": "ready", "version": "0.2.0"}
    assert world.asked == [releases.FEED, "MUSAI-0.2.0-delta.nupkg"] and world.installed == []
    assert updates.look(line, "https://x") == "ready" and len(world.asked) == 2  # the next check-in downloads nothing
    assert updates.restart() is True and world.installed == [{"silent": False, "restart": True, "restart_args": []}]


def test_an_app_that_skipped_versions_gets_the_whole_one(world):
    world.broken_changes = True
    assert updates.look(world.publish(), "https://x") == "ready"
    assert world.asked[-1] == "MUSAI-0.2.0-full.nupkg"


def test_the_list_says_which_version_the_changes_are_from(world):
    """December 24, 2026: from beta.14 to beta.16 the changes since beta.15 were downloaded, and failed, first."""
    assert updates.look(world.publish(since="0.1.5"), "https://x") == "ready"
    assert world.asked == [releases.FEED, "MUSAI-0.2.0-full.nupkg"]
    updates.look("", "https://x")
    world.asked.clear()
    world.version = "0.1.5"
    assert updates.look(world.publish(since="0.1.5"), "https://x") == "ready"
    assert world.asked == [releases.FEED, "MUSAI-0.2.0-delta.nupkg"]


@pytest.mark.parametrize("attack", ("list", "file", "name"))
def test_a_file_changed_on_github_is_refused(world, attack):
    line = world.publish(**({"FileName": "../evil.nupkg"} if attack == "name" else {}))
    if attack == "list":
        world.github[f"https://x/v0.2.0/{releases.FEED}"] += b" "
    if attack == "file":
        world.github["https://x/v0.2.0/MUSAI-0.2.0-delta.nupkg"] = world.github["https://x/v0.2.0/MUSAI-0.2.0-full.nupkg"] = b"evil"
    assert updates.look(line, "https://x") == "failed" and updates.restart() is False and world.installed == []
    assert not list(paths.UPDATES.glob("*.nupkg"))
    assert updates.look(world.publish(), "https://x") == "ready"  # and the right files work afterwards


def test_no_release_no_internet_or_the_newest_already(world, monkeypatch):
    assert updates.look("", "https://x") == "" and world.asked == []
    world.github.clear()
    assert updates.look(f"0.2.0 {SHA}", "https://x") == "failed"
    world.newer = False
    assert updates.look(world.publish(), "https://x") == "" and updates.now()["version"] == ""
    monkeypatch.setattr(updates, "installed", lambda: False)  # run from the source code
    world.asked.clear()
    assert updates.look(world.publish(), "https://x") == "" and world.asked == []


def test_a_version_taken_back_is_not_offered_any_more(world):
    assert updates.look(world.publish(), "https://x") == "ready"
    assert updates.look("", "https://x") == "" and updates.now() == {"step": "", "version": ""}
    assert updates.restart() is False


def test_a_version_left_ready_installs_at_the_next_start_but_is_tried_once(world, monkeypatch):
    published = lambda version: monkeypatch.setattr(updates, "_published", lambda: f"{version} {SHA}" if version else "")
    updates.install_waiting(["--background"])
    assert world.installed == []
    world.pending = types.SimpleNamespace(Version="0.2.0")
    for taken_back in ("", "0.1.0"):  # downloaded, and then the owner thought better of it
        published(taken_back)
        updates.install_waiting(["--background"])
        assert world.installed == []
    published("0.2.0")
    updates.install_waiting(["--background"])
    updates.install_waiting(["--background"])  # it did not install, so the app opens as it is
    assert world.installed == [["--background"]]
    world.pending = types.SimpleNamespace(Version="0.3.0")
    published("0.3.0")
    updates.install_waiting([])
    assert len(world.installed) == 2


PAGES = r'''
import json, sys, time, types
kept = {}
sys.modules["keyring"] = types.SimpleNamespace(get_password=lambda s, n: kept.get(n),
    set_password=lambda s, n, v: kept.__setitem__(n, v), delete_password=lambda s, n: kept.pop(n))
from musai.desktop import account, control, database, keys, server, updates
database.prepare(); keys.load()
from musai import jobs
from musai.web.app import app
from fastapi.testclient import TestClient
def known(**changed):
    account._keep({"key": "k", "checked": time.time(), "access": "approved", "email": "ana@uach.mx", "name": "Ana", "picture": "",
                   "off": [], "minimum": "", "release": "9.0.0 " + "a" * 64, **changed})
closed, out = [], {}
control.quit_app = lambda **k: closed.append(1)
with TestClient(server.Lock(app, "k", 5000), base_url="http://127.0.0.1:5000", follow_redirects=True) as c:
    known(); c.get("/desktop/open?k=k")
    shown = lambda path: 'aria-labelledby="desktop-update-title" hidden' not in (page := c.get(path).text) and "Restart to update" in page
    both = ("/", "/settings?tab=computer"); c.get("/lang/en")
    out["nothing"] = [shown(path) for path in both]
    updates._step, updates._version = "ready", "9.0.0"; updates.restart = lambda *a: True
    out["ready"] = [shown(path) for path in both]
    out["version"] = "MUS+AI version 0." in c.get("/settings?tab=computer").text
    jobs.any_alive = lambda: True
    out["working"] = ["working on something now" in c.post("/desktop/signin/update").text, len(closed)]
    known(minimum="9.0.0"); page = c.get("/").text
    out["outdated"] = ["Update MUS+AI" in page, "Restart to update" in page, "/v9.0.0/MUSAI-win-Setup.exe" in page]
    jobs.any_alive = lambda: False
    c.post("/desktop/signin/update"); out["closed"] = len(closed)
    updates._step = "failed"; out["by_hand"] = "/v9.0.0/MUSAI-win-Setup.exe" in c.get("/").text
print(json.dumps(out))
'''


def test_the_pages_offer_it_and_never_close_the_app_during_work(tmp_path):
    seen = start("desktop", PAGES, tmp_path, MUSAI_DATA_DIR=str(tmp_path / "data"))
    assert seen == {"nothing": [False, False], "ready": [True, True], "version": True, "working": [True, 0],
                    "outdated": [True, True, False], "closed": 1, "by_hand": True}


def test_the_oldest_version_allowed_must_be_one_people_can_download(monkeypatch):
    from sqlmodel import Session, SQLModel, create_engine

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as sess:
        for release, minimum in (("", "0.2.0"), (f"0.1.0 {SHA}", "0.2.0"), ("0.2.0", "")):
            with pytest.raises(ValueError):
                switches.save(sess, actor="owner", release=release, minimum=minimum)
        switches.save(sess, actor="owner", release=f"0.2.0 {SHA}", minimum="0.2.0")
        assert switches.read(sess) == {"off": [], "minimum": "0.2.0", "release": f"0.2.0 {SHA}", "own_ai": "owner"}
