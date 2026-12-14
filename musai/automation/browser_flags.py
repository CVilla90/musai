"""Extra Chromium flags for every browser MUS+AI launches, from the CHROMIUM_ARGS setting.

MUS+AI launches Chromium from some forty places. On Replit's servers, which have no graphics
hardware, a launch spent minutes retrying a GPU process that could not initialise
("Exiting GPU process due to errors during initialization", December 14, 2026), so every cloud
Moodle job froze at "starting Chromium". ``--disable-gpu`` is the standard cure, and it must reach
every launch, including ones written later, so it is added in one place: ``install()`` wraps
Playwright's ``BrowserType.launch`` and appends the configured flags to whatever ``args`` the
caller passed. With CHROMIUM_ARGS empty (the default, and the owner's PC) nothing is wrapped.
"""

from __future__ import annotations

import shlex

_MARK = "_musai_extra_args"


def flags(raw: str) -> list[str]:
    """CHROMIUM_ARGS text → a list of flags. Only ``--`` flags are kept."""
    return [part for part in shlex.split(raw or "") if part.startswith("--")]


def install(raw: str | None = None) -> list[str]:
    """Append the configured flags to every Chromium launch. Returns the flags now in force.

    Safe to call more than once: a second call replaces the flags instead of stacking them.
    """
    from playwright.sync_api import BrowserType

    if raw is None:
        from musai.config import settings
        raw = settings.chromium_args
    extra = flags(raw)
    original = getattr(BrowserType.launch, "__wrapped__", BrowserType.launch)
    if not extra:
        BrowserType.launch = original
        return []

    def launch(self, *args, **kwargs):
        kwargs["args"] = [*(kwargs.get("args") or []), *extra]
        return original(self, *args, **kwargs)

    launch.__wrapped__ = original
    setattr(launch, _MARK, extra)
    BrowserType.launch = launch
    return extra
