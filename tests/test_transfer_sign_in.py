"""Backups, restores and the restore's safety check sign in directly to the course's own Moodle (December 21, 2026).

The Campus Virtual portal was down on December 20 while every direct sign-in worked, and it may not list
Capacitación courses. Like grading and the gradebook export, these open a course with a known Moodle space
directly; the portal is only the fallback for a course whose space MUS+AI does not know. Either way the landing
is checked against the mapped space.
"""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from musai.automation import moodle_export
from musai.automation.moodle_direct import MoodleSourceError

IDENTITY = SimpleNamespace(username="teacher", password="secret")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def roads(monkeypatch):
    calls = []
    landed = {"host": None}

    def open_course(page, *, host, idc, identity, **kwargs):
        calls.append(("direct", host, idc))
        landed["host"] = landed["host"] or host
        return f"https://{host}"

    def login(page, base, user, password):
        calls.append(("portal", user))

    def find_tile(page, idc, materia, grupo):
        calls.append(("tile", idc))
        return (object(), "virtual3.uach.mx") if landed.get("tile", True) else (None, None)

    monkeypatch.setattr(moodle_export, "open_course", open_course)
    monkeypatch.setattr(moodle_export, "_login_campusvirtual", login)
    monkeypatch.setattr(moodle_export, "_find_tile", find_tile)
    monkeypatch.setattr(moodle_export, "_open_course", lambda context, page, tile, hint: "portal-page")
    monkeypatch.setattr(moodle_export, "resolve_landed_host",
                        lambda page, hint=None, idc=None: landed["host"] or hint)
    return calls, landed


def test_a_course_on_a_known_space_is_opened_directly(roads):
    calls, _ = roads
    page, host = moodle_export.enter_course_page(None, "page", idc="9046", identity=IDENTITY,
                                                 expect_host="capacitacion.uach.mx")
    assert (page, host) == ("page", "capacitacion.uach.mx")
    assert calls == [("direct", "capacitacion.uach.mx", "9046")]  # the portal is never touched


def test_the_portal_is_only_the_fallback_for_an_unknown_space(roads):
    calls, landed = roads
    for unknown in (None, "", moodle_export.PORTAL):
        calls.clear()
        page, host = moodle_export.enter_course_page(None, "page", idc="9046", identity=IDENTITY, expect_host=unknown)
        assert (page, host) == ("portal-page", "virtual3.uach.mx")
        assert calls == [("portal", "teacher"), ("tile", "9046")]
    landed["tile"] = False
    with pytest.raises(moodle_export.CourseNotOpened, match="Course tile not found for idc=9046"):
        moodle_export.enter_course_page(None, "page", idc="9046", identity=IDENTITY)


def test_a_landing_on_another_space_or_a_failed_sign_in_is_refused(roads, monkeypatch):
    _, landed = roads
    landed["host"] = "aulas1.uach.mx"
    with pytest.raises(moodle_export.CourseNotOpened, match="opened on aulas1.uach.mx, but MUS\\+AI has this course on virtual3"):
        moodle_export.enter_course_page(None, "page", idc="9046", identity=IDENTITY, expect_host="virtual3.uach.mx")

    def refused(page, **kwargs):
        raise MoodleSourceError("Moodle sign-in failed. Check the saved password and selected space.")

    monkeypatch.setattr(moodle_export, "open_course", refused)
    with pytest.raises(moodle_export.CourseNotOpened, match="Moodle sign-in failed"):
        moodle_export.enter_course_page(None, "page", idc="9046", identity=IDENTITY, expect_host="virtual3.uach.mx")

    def two_spaces(page, idc, materia, grupo):
        raise moodle_export.HostUnresolved("Campus Virtual lists course id 9046 on more than one Moodle space.")

    monkeypatch.setattr(moodle_export, "_find_tile", two_spaces)
    with pytest.raises(moodle_export.CourseNotOpened, match="more than one Moodle space"):
        moodle_export.enter_course_page(None, "page", idc="9046", identity=IDENTITY)


def _portal_calls(path: Path, skip: set[str]) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef) or function.name in skip:
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("_login_campusvirtual", "_find_tile"):
                found.append(f"{path.name}:{function.name}")
    return found


def test_backups_restores_and_safety_checks_open_courses_only_through_the_shared_opener():
    """`verify_course` is a command-line reader of the owner's own account, kept on the portal."""
    automation = ROOT / "musai" / "automation"
    assert _portal_calls(automation / "backup.py", set()) == []
    assert _portal_calls(automation / "restore.py", {"verify_course"}) == []
