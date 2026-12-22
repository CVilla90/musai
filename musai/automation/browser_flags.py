"""Which browser MUS+AI launches, and with which extra flags. The one place that decides.

MUS+AI launches Chromium from some forty places, and both choices must reach every launch,
including ones written later. ``install()`` wraps Playwright's ``BrowserType.launch`` once:

* **CHROMIUM_ARGS** are appended to whatever ``args`` the caller passed. On Replit's servers, which
  have no graphics hardware, a launch spent minutes retrying a GPU process that could not
  initialise (December 14, 2026); ``--disable-gpu`` cures it, and on a laptop it saves memory.
* **BROWSER_CHANNEL** drives an installed browser ("msedge") instead of Playwright's own. If it
  won't start (removed, blocked by a policy, or an update Playwright can't drive yet), the same
  launch is tried once with Playwright's browser, so a job never fails for that alone.

With both empty (the default, and the owner's PC) nothing is wrapped.

On the desktop, scheduled work also runs its browser at a lower priority (``gently``), so a
professor using the computer for something else doesn't feel it.
"""

from __future__ import annotations

import logging
import shlex
from contextlib import contextmanager
from contextvars import ContextVar

from musai import paths

_MARK = "_musai_extra_args"
_log = logging.getLogger("uvicorn.error")


_gently: ContextVar[bool] = ContextVar("musai_gently", default=False)


@contextmanager
def gently():
    """Browsers launched inside this block give way to the professor's own programs."""
    token = _gently.set(True)
    try:
        yield
    finally:
        _gently.reset(token)


def _give_way() -> None:
    """Lower Playwright's helper program just before it starts the browser, which inherits it."""
    from musai.desktop import win

    try:
        win.lower_children("node.exe")
    except OSError:  # only a courtesy: never a reason to fail the work
        _log.info("the browser runs at normal priority")


def flags(raw: str) -> list[str]:
    """CHROMIUM_ARGS text → a list of flags. Only ``--`` flags are kept."""
    return [part for part in shlex.split(raw or "") if part.startswith("--")]


def install(raw: str | None = None, channel: str | None = None) -> list[str]:
    """Apply the configured browser and flags to every launch. Returns the flags now in force.

    Safe to call more than once: a second call replaces the choice instead of stacking it.
    """
    from playwright.sync_api import BrowserType, Error

    from musai.config import settings

    raw = settings.chromium_args if raw is None else raw
    channel = settings.browser_channel if channel is None else channel
    extra = flags(raw)
    original = getattr(BrowserType.launch, "__wrapped__", BrowserType.launch)
    if not extra and not channel:
        BrowserType.launch = original
        return []

    def launch(self, *args, **kwargs):
        if _gently.get() and paths.MODE == paths.DESKTOP:
            _give_way()
        if extra:
            kwargs["args"] = [*(kwargs.get("args") or []), *extra]
        if not channel or kwargs.get("channel") or kwargs.get("executable_path"):
            return original(self, *args, **kwargs)
        try:
            return original(self, *args, channel=channel, **{k: v for k, v in kwargs.items() if k != "channel"})
        except Error as error:
            _log.warning("%s did not start (%s); trying Playwright's own browser",
                         channel, str(error).splitlines()[0][:200] if str(error) else "no reason given")
            return original(self, *args, **kwargs)

    launch.__wrapped__ = original
    setattr(launch, _MARK, extra)
    BrowserType.launch = launch
    return extra
