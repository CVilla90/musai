"""Grading signs in directly to the course's own Moodle, never through the Campus Virtual portal when the host
is known (December 21, 2026). The portal was down on December 20 while every direct sign-in worked; messages
had already moved. The portal stays only as the fallback for a course whose Moodle host is unknown."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from musai.grading import activity_grader, activity_submission

GRADING = Path(activity_grader.__file__).parent
#: Not used by the web app (only its pure checks are): the old Partial 2 command-line session.
NOT_WEB = {"partial2_workflow.py"}


class SignedIn(Exception):
    """Stops the run right after the sign-in: nothing past it is under test here."""


class _Browser:
    closed = False

    def new_context(self, **kwargs):
        return SimpleNamespace(new_page=lambda: SimpleNamespace(name="page"))

    def close(self):
        self.closed = True


class _Playwright:
    def __init__(self):
        self.browser = _Browser()
        self.chromium = SimpleNamespace(launch=lambda **kwargs: self.browser)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def roads(monkeypatch):
    seen = {"direct": [], "portal": []}

    def direct(page, *, host, idc, identity, **kwargs):
        seen["direct"].append((host, idc, identity))
        raise SignedIn

    def portal(context, page, idc, **kwargs):
        seen["portal"].append(idc)
        raise SignedIn

    monkeypatch.setattr(activity_grader, "open_course", direct)
    monkeypatch.setattr(activity_grader, "enter_course", portal)
    monkeypatch.setattr(activity_grader, "ensure_subprocess_capable_loop", lambda: None)
    return seen


def _course(server="virtual3", env="production"):
    return SimpleNamespace(id=7, moodle_course_id="582", moodle_server=server, moodle_env=env)


def _assignment():
    return SimpleNamespace(id=3, course_id=7, moodle_cmid=801, moodle_modname="assign", name="Homework 2")


@pytest.mark.parametrize("server, env, host", [("virtual3", "production", "virtual3.uach.mx"),
                                               ("aulas1.uach.mx", "production", "aulas1.uach.mx"),
                                               ("", "staging", "capacitacion.uach.mx")])
def test_a_course_with_a_known_moodle_signs_in_directly(roads, server, env, host):
    identity = object()
    with pytest.raises(SignedIn):
        activity_grader.open_mapped_course(SimpleNamespace(new_page=lambda: "page"), _course(server, env), identity)
    assert roads == {"direct": [(host, "582", identity)], "portal": []}


@pytest.mark.parametrize("server", ["", "campusvirtual.uach.mx", "example.com"])
def test_only_a_course_with_no_known_moodle_falls_back_to_the_portal(roads, server):
    with pytest.raises(SignedIn):
        activity_grader.open_mapped_course(SimpleNamespace(new_page=lambda: "page"), _course(server), object())
    assert roads == {"direct": [], "portal": ["582"]}


def test_the_grades_preview_and_the_submission_download_sign_in_directly(roads, monkeypatch, tmp_path):
    """Step 4's preview (`read_assignment`) and the download of a submitted file, end to end up to the sign-in."""
    for module in (activity_grader, activity_submission):
        monkeypatch.setattr(module, "sync_playwright", _Playwright)
    monkeypatch.setattr(activity_submission, "ensure_subprocess_capable_loop", lambda: None)
    with pytest.raises(SignedIn):
        activity_grader.read_assignment(course=_course(), activity=_assignment(), identity="me")
    with pytest.raises(SignedIn):
        activity_submission.download_submission(course=_course(), activity=_assignment(), identity="me",
                                                destination=tmp_path)
    assert roads["direct"] == [("virtual3.uach.mx", "582", "me")] * 2 and roads["portal"] == []


def _portal_calls(path: Path) -> list[str]:
    """Functions in `path` that call the portal sign-in (`enter_course` or `_login_campusvirtual`)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name in ("enter_course", "_login_campusvirtual"):
                    found.append(function.name)
    return found


def test_no_grading_road_signs_in_through_the_portal_but_the_fallback():
    """The writers (one grade, a batch, zeros) and the quiz paths reach the sign-in only after their plan checks,
    so this guard covers them: the one portal call left in grading is `open_mapped_course`'s fallback."""
    calls = {path.name: _portal_calls(path) for path in sorted(GRADING.glob("*.py")) if path.name not in NOT_WEB}
    assert {name: found for name, found in calls.items() if found} == {"activity_grader.py": ["open_mapped_course"]}
