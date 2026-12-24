"""The three ways MUS+AI runs (`musai/paths.py`), each started in its own clean process."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from musai import paths
from musai.version import VERSION

PROJECT = Path(__file__).resolve().parent.parent
HEAVY = ("playwright", "pandas", "numpy", "openpyxl", "pypdfium2", "PIL", "google.genai", "musai.automation.sega")


def start(mode, code, folder, **extra):
    """Run `code` as MUS+AI would start in `mode`, from an empty folder, and return what it prints."""
    clean = {key: value for key, value in os.environ.items()
             if not key.startswith(("MUSAI_", "DATABASE_URL", "MOODLE_PWD_"))}
    env = {**clean, "MUSAI_MODE": mode, "PYTHONPATH": str(PROJECT), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8", "PYTHONWARNINGS": "ignore", **extra}
    done = subprocess.run([sys.executable, "-c", code], cwd=folder, env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


SURVEY = f"""
import json, sys
from fastapi.testclient import TestClient
from musai import paths
from musai.version import VERSION
from musai.config import settings
from musai.web.app import app
with TestClient(app, base_url="http://localhost") as client:
    pages = {{path: client.get(path, follow_redirects=False).status_code for path in ("/", "/about", "/health")}}
    script = client.get("/").text
print(json.dumps({{
    "paths": sorted({{route.path for route in app.routes if hasattr(route, "path")}}), "pages": pages,
    "heavy": [name for name in {HEAVY!r} if name in sys.modules],
    "database": settings.database_url, "key": settings.gemini_api_key, "channel": settings.browser_channel,
    "data": str(paths.DATA), "release": settings.diagnostics_release}}))
"""


def test_the_cloud_serves_no_courses_and_loads_nothing_heavy(tmp_path):
    seen = start("cloud", SURVEY, tmp_path, DATABASE_URL="sqlite:///./cloud.db")
    assert seen["heavy"] == [] and seen["pages"] == {"/": 200, "/about": 200, "/health": 200}
    assert "/admin" in seen["paths"]
    assert not [path for path in seen["paths"] if path.startswith(("/course", "/settings", "/webhook", "/cockpit", "/work"))]


CLOUD_PAGES = """
import json, re
from fastapi.testclient import TestClient
from sqlmodel import Session
from musai.config import settings
from musai.db import engine
from musai.web import auth
from musai.web.app import app, templates
def links(html): return sorted(set(re.findall(r'(?:href|action)="(/[^"#?]*)', html)))
with TestClient(app, base_url="http://localhost") as client:
    out = {"public": client.get("/").text, "about": client.get("/about").text,
           "install": client.get("/install").text}
    out["too_soon"] = client.get("/download", headers={"accept": "text/html"}).status_code
    from musai import switches
    from sqlmodel import Session
    from sqlalchemy import event
    asked = []
    event.listen(engine, "before_cursor_execute", lambda *a: asked.append(a[2]))
    for page in ("/", "/about", "/install", "/terms", "/health"): client.get(page)
    out["woke_the_database"] = asked[:3]
    with Session(engine) as sess:
        switches.save(sess, actor="owner", release="0.2.0 " + "a" * 64); sess.commit()
    out["download"] = client.get("/download", follow_redirects=False).headers["location"]
    me = {"email": settings.owner_email, "name": "Owner", "via": "google"}
    auth.current_user = lambda request: me
    templates.env.globals["current_user"] = lambda request: me
    import musai.web.routes_admin as admin
    admin.is_panel_owner = lambda request: True
    templates.env.globals["is_panel_owner"] = lambda request: True
    page = client.get("/admin", follow_redirects=False)
    out["status"], out["admin"] = page.status_code, page.text
    served = [route.path_regex for route in app.routes if hasattr(route, "path_regex")]
    out["dead"] = [link for name in ("public", "about", "install", "admin") for link in links(out[name])
                   if not any(route.match(link) for route in served)]
print(json.dumps(out))
"""


def test_the_cloud_offers_the_download_and_only_the_owners_admin(tmp_path):
    seen = start("cloud", CLOUD_PAGES, tmp_path, DATABASE_URL="sqlite:///./cloud.db", SESSION_SECRET="s" * 40,
                 GOOGLE_CLIENT_ID="x", GOOGLE_CLIENT_SECRET="y", OWNER_EMAIL="owner@uach.mx")
    assert "Sign in with Google" not in seen["public"] and "manifest" not in seen["public"]
    assert "Install MUS+AI" not in seen["public"] and 'href="/auth/login?next=/admin"' in seen["public"]
    assert 'href="/download"' in seen["public"] and 'href="/download"' in seen["install"]
    assert seen["too_soon"] == 404 and seen["download"].endswith("/v0.2.0/MUSAI-win-Setup.exe")
    assert seen["woke_the_database"] == []  # it is billed by the time awake, and anyone can open these pages
    assert seen["status"] == 200 and 'href="/admin"' in seen["admin"]
    assert 'href="/install"' in seen["public"] and "Windows protected your PC" in seen["install"]
    assert "passes through MUS+AI's server" in seen["install"].replace("&#39;", "'")  # the AI relay, said plainly
    assert seen["dead"] == []  # the sidebar once led to pages the cloud doesn't have
    assert not [link for link in ("/settings", "/special-exams") if link in seen["admin"]]


def test_the_clouds_packages_are_the_web_apps_same_versions():
    def pins(name):
        lines = (PROJECT / name).read_text(encoding="utf-8").splitlines()
        return {line.strip() for line in lines if "==" in line and not line.startswith("#")}

    assert pins("requirements-cloud.txt") < pins("requirements.txt")
    assert not [pin for pin in pins("requirements-cloud.txt") if pin.startswith(("playwright", "pandas", "pillow", "pypdfium2"))]


def test_the_installer_is_built_from_locked_packages():
    """Every package of the build has a hash, and the versions are the ones the suite runs with."""
    asked = "\n".join((PROJECT / name).read_text(encoding="utf-8") for name in
                      ("requirements.txt", "requirements-desktop.txt", "installer/tools.txt"))
    plain = lambda name: re.sub(r"[-_.]+", "-", name).lower()
    wanted = {(plain(name), version) for name, version in re.findall(r"^([\w.-]+)(?:\[\w,]+)?==(\S+)", asked, re.M)}
    entries = re.split(r"\n(?=\S)", (PROJECT / "installer/locked.txt").read_text(encoding="utf-8").strip())
    locked = {(plain(name), version) for entry in entries for name, version in re.findall(r"^([\w.-]+)==(\S+)", entry)}
    assert len(wanted) > 25 and wanted <= locked, f"Make installer/locked.txt again (see tools.txt): {wanted - locked}"
    assert len(locked) == len(entries) and all("--hash=sha256:" in entry for entry in entries)
    build = (PROJECT / ".github/workflows/desktop.yml").read_text(encoding="utf-8")
    assert re.findall(r"pip install .*", build) == ["pip install -q --require-hashes -r installer/locked.txt"]


def test_the_desktop_app_writes_only_in_its_data_folder(tmp_path):
    here, data = tmp_path / "somewhere else", tmp_path / "José Núñez 100% #1" / "MUSAI-data"
    here.mkdir()
    # Another program's settings, and a stray .env where the app happens to start.
    (here / ".env").write_text("GEMINI_API_KEY=not-ours\nDATABASE_URL=sqlite:///./wrong.db\n", encoding="utf-8")
    before = {file for file in PROJECT.iterdir()}
    seen = start("desktop", SURVEY, here, MUSAI_DATA_DIR=str(data), GEMINI_API_KEY="not-ours",
                 DATABASE_URL="postgresql://someone-else/db")
    assert seen["pages"]["/health"] == 200 and seen["key"] == "" and seen["channel"] == "msedge"
    assert seen["database"] == f"sqlite:///{(data / 'musai.db').as_posix()}" and seen["data"] == str(data)
    assert not [path for path in seen["paths"] if path.startswith(("/admin", "/webhook"))]
    assert any(path.startswith("/course") for path in seen["paths"])
    assert (data / "musai.db").is_file()
    assert seen["release"] == VERSION  # each error it reports says which version had it
    assert [file.name for file in here.iterdir()] == [".env"]
    assert {file for file in PROJECT.iterdir()} == before


FOLDERS = """
import importlib, json, pkgutil
import musai
from pathlib import Path
from musai import paths
from musai.version import VERSION
found = {}
for module in pkgutil.walk_packages(musai.__path__, "musai."):
    if module.name.startswith(("musai.runner", "musai.seed", "musai.susai")) or module.name.endswith("__main__"):
        continue
    for name, value in vars(importlib.import_module(module.name)).items():
        if isinstance(value, Path) and name.isupper():
            found[f"{module.name}.{name}"] = str(value)
print(json.dumps(found))
"""


def test_every_folder_the_desktop_app_writes_to_is_in_its_data_folder(tmp_path):
    """A new module that saves next to the program would lose its files at the next update."""
    data = tmp_path / "data"
    found = start("desktop", FOLDERS, tmp_path, MUSAI_DATA_DIR=str(data))
    outside = {name for name, value in found.items() if data not in (Path(value), *Path(value).parents)}
    assert outside == {"musai.paths.PROGRAM", "musai.assistant.help.HELP_DIR", "musai.i18n.audit.TEMPLATES",
                       "musai.seed.SAMPLE_ODS", "musai.web.app.TEMPLATES_DIR", "musai.web.app.FOUNDER_PORTRAIT",
                       "musai.desktop.window.ICON", "musai.web.pwa.ASSETS", "musai.web.pwa.UI_ASSETS"} & set(found) | {"musai.paths.PROGRAM"}
    assert len(found) > 25


def test_the_desktop_app_never_signs_in_with_a_password_from_the_environment(tmp_path):
    said = start("desktop", """
import json
from musai.automation import credentials
out = []
for who in (None, "someone"):
    try: credentials.resolve(who); out.append("signed in")
    except credentials.CredentialsMissing as refused: out.append(str(refused))
print(json.dumps(out))
""", tmp_path, MUSAI_DATA_DIR=str(tmp_path / "data"), UACH_USERNAME="x", UACH_PASSWORD="y",
                 MOODLE_PWD_SOMEONE="z", MUSAI_UACH_USERNAME="x", MUSAI_UACH_PASSWORD="y")
    assert said == ["Save your Moodle password in Settings first."] * 2


def test_an_unknown_mode_or_a_data_folder_inside_the_program_is_refused(monkeypatch):
    monkeypatch.setenv("MUSAI_MODE", "clowd")
    with pytest.raises(RuntimeError, match="MUSAI_MODE"):
        paths._mode()
    for inside in (PROJECT, PROJECT / "data"):
        monkeypatch.setenv("MUSAI_DATA_DIR", str(inside))
        with pytest.raises(RuntimeError, match="updates replace it"):
            paths._data(paths.DESKTOP)


def test_the_default_mode_is_unchanged():
    assert paths.MODE == paths.DEV and paths.DATA == PROJECT


def test_no_page_runs_a_script_from_another_site():
    for template in (PROJECT / "musai/web/templates").rglob("*.html"):
        outside = re.findall(r"""<(?:script|link|iframe)\b[^>]*(?:src|href)=["'](?:https?:)?//[^"']+""",
                             template.read_text(encoding="utf-8"))
        assert outside == [], template.name
