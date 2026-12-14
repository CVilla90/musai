"""CHROMIUM_ARGS reaches every Chromium launch, and does nothing when empty."""

import pytest
from playwright.sync_api import BrowserType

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
