"""CHROMIUM_ARGS reaches every Chromium launch, and does nothing when empty."""

import pytest
from playwright.sync_api import BrowserType, Error

from musai.automation import browser_flags


@pytest.fixture(autouse=True)
def _restore_launch():
    original = getattr(BrowserType.launch, "__wrapped__", BrowserType.launch)
    yield
    BrowserType.launch = original


def test_only_double_dash_flags_are_kept():
    assert browser_flags.flags(' --disable-gpu  rm  -rf --lang="es MX" ') == [
        "--disable-gpu", "--lang=es MX"]
    assert browser_flags.flags("") == []


def test_the_flags_are_appended_to_what_the_caller_passed(monkeypatch):
    seen = {}

    def fake_launch(self, **kwargs):
        seen.update(kwargs)
        return "browser"

    monkeypatch.setattr(BrowserType, "launch", fake_launch)
    assert browser_flags.install("--disable-gpu") == ["--disable-gpu"]
    assert BrowserType.launch(object(), headless=True, args=["--lang=es"]) == "browser"
    assert seen == {"headless": True, "args": ["--lang=es", "--disable-gpu"]}

    seen.clear()
    BrowserType.launch(object(), headless=True)
    assert seen["args"] == ["--disable-gpu"]


def test_installing_twice_replaces_and_empty_unwraps(monkeypatch):
    def fake_launch(self, **kwargs):
        return kwargs.get("args")

    monkeypatch.setattr(BrowserType, "launch", fake_launch)
    browser_flags.install("--disable-gpu")
    browser_flags.install("--disable-gpu --no-zygote")
    assert BrowserType.launch(object()) == ["--disable-gpu", "--no-zygote"]
    assert browser_flags.install("") == []
    assert BrowserType.launch is fake_launch


def test_an_installed_browser_is_tried_first_and_playwrights_own_is_the_fallback(monkeypatch):
    launches = []

    def fake_launch(self, **kwargs):
        launches.append(kwargs)
        if kwargs.get("channel") == "msedge" and broken:
            raise Error("Chromium distribution 'msedge' is not found\nmore")
        return kwargs.get("channel", "own")

    monkeypatch.setattr(BrowserType, "launch", fake_launch)
    browser_flags.install("--disable-gpu", channel="msedge")
    broken = False
    assert BrowserType.launch(object(), headless=True) == "msedge"
    broken = True
    assert BrowserType.launch(object(), headless=True) == "own"
    assert launches[-1] == {"headless": True, "args": ["--disable-gpu"]}  # flags once, no channel
    broken, count = False, len(launches)
    assert BrowserType.launch(object(), channel="chrome") == "chrome"  # a caller's own choice stands
    assert len(launches) == count + 1


def test_a_browser_that_never_starts_still_fails_with_its_reason(monkeypatch):
    def fake_launch(self, **kwargs):
        raise Error(f"no browser {kwargs.get('channel')}")

    monkeypatch.setattr(BrowserType, "launch", fake_launch)
    browser_flags.install("", channel="msedge")
    with pytest.raises(Error, match="no browser None"):
        BrowserType.launch(object())
