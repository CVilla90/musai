"""Native Moodle sign-in and read-only course discovery on one selected UACH host.

Session reuse (task 06, December 13, 2026). Every MUSAI job opens its own browser, and each one
used to sign in again: a professor's normal work session produced a Moodle login per action,
which is slow and looks wrong in UACH's logs. `sign_in` now keeps the Moodle session cookies of a
successful sign-in **in this process's memory only** and offers them to the next job for the same
account and host. A reused session is accepted only after Moodle renders an authenticated page;
otherwise MUS+AI signs in normally.

The cache key is the host, the Moodle username and a fingerprint of the password, so another
account can never receive the cookies and a changed password never reuses the old session.
Entries expire after `SESSION_IDLE_S` without use or `SESSION_MAX_S` in total. Saving or deleting
a credential, signing out of MUS+AI and finishing a restore call `forget`. Pass `fresh=True`
where a check must not share the writer's session (an independent readback).
"""

import hashlib
import re
import threading
import time
from collections import Counter
from urllib.parse import parse_qs, urlsplit

from musai.moodle_spaces import PORTAL, source_host

_CATALOG_METHOD = "core_course_get_enrolled_courses_by_timeline_classification"
_SIGNED_IN = 'a[href*="/login/logout.php"]'

#: A reused session must have been used within this window, and be younger than the cap.
#: Moodle's own timeout is longer; these keep a forgotten session from outliving the work.
SESSION_IDLE_S = 20 * 60
SESSION_MAX_S = 60 * 60

_sessions: dict[tuple[str, str, str], dict] = {}
_lock = threading.Lock()
#: Process-wide counts, read by tests and diagnostics: full sign-ins vs reused sessions.
stats: Counter = Counter()


class MoodleSourceError(RuntimeError):
    pass


class SignInRefused(MoodleSourceError):
    """Moodle answered, and did not accept the saved username and password."""


class MoodleUnavailable(MoodleSourceError):
    """Moodle answered with an error page."""


#: Chromium's words for "this computer has no internet", against a server that does not answer.
_OFFLINE = re.compile(r"ERR_(?:INTERNET_DISCONNECTED|NAME_NOT_RESOLVED|NETWORK_|ADDRESS_UNREACHABLE|PROXY_)")
_SILENT = re.compile(r"ERR_(?:CONNECTION_|TIMED_OUT|EMPTY_RESPONSE|SSL_|HTTP)|Timeout \d+ms exceeded")


def trouble(exc: Exception, host: str) -> str:
    """Why Moodle could not be used, in one sentence a professor can act on.

    A wrong password, no internet and a Moodle that is down used to share one message about the
    password, so people replaced a password that was fine.
    """
    text = str(exc)
    if isinstance(exc, SignInRefused):
        return f"{host} didn't accept your saved Moodle username or password. Check them in Settings → Passwords."
    if _OFFLINE.search(text):
        return f"This computer couldn't reach {host}. Check your internet connection and try again."
    if isinstance(exc, MoodleUnavailable) or _SILENT.search(text):
        return f"{host} isn't answering right now. Try again in a few minutes; your saved password was not the problem."
    return f"MUS+AI couldn't read {host}. Try again, or check the Moodle space in Settings → Moodle spaces."


def _key(host: str, identity) -> tuple[str, str, str]:
    username = (identity.username or "").strip().lower()
    fingerprint = hashlib.sha256(f"{username}\0{identity.password}".encode()).hexdigest()
    return host.lower(), username, fingerprint


def _cached_cookies(key) -> list[dict] | None:
    now = time.monotonic()
    with _lock:
        entry = _sessions.get(key)
        if entry and (now - entry["used"] > SESSION_IDLE_S or now - entry["created"] > SESSION_MAX_S):
            _sessions.pop(key, None)
            entry = None
        return [dict(cookie) for cookie in entry["cookies"]] if entry else None


def _remember(key, cookies: list[dict]) -> None:
    if not isinstance(cookies, list) or not cookies or not all(isinstance(c, dict) for c in cookies):
        return
    now = time.monotonic()
    with _lock:
        if cookies:
            created = _sessions.get(key, {}).get("created", now)
            _sessions[key] = {"cookies": [dict(c) for c in cookies], "created": created, "used": now}


def _touch(key) -> None:
    with _lock:
        if key in _sessions:
            _sessions[key]["used"] = time.monotonic()


def forget(*, username: str | None = None, host: str | None = None) -> int:
    """Drop cached Moodle sessions: all of them, or those for one account and/or host."""
    user = (username or "").strip().lower()
    with _lock:
        doomed = [key for key in _sessions
                  if (not user or key[1] == user) and (not host or key[0] == host.lower())]
        for key in doomed:
            _sessions.pop(key, None)
    return len(doomed)


def origin_for(host: str) -> str:
    if not host or host == PORTAL or source_host(host) != host:
        raise MoodleSourceError("Choose a direct UACH Moodle space.")
    return f"https://{host}"


def open_page(page, url: str, *, origin: str):
    response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
    if response is not None and response.status >= 500:
        raise MoodleUnavailable("The selected Moodle page is unavailable.")
    if response is None or not response.ok or not page.url.startswith(origin + "/"):
        raise MoodleSourceError("The selected Moodle page is unavailable.")
    return response


#: Resource types a `lean` session never downloads: nothing MUS+AI reads depends on them.
_HEAVY = frozenset({"image", "media", "font"})


def _reuse(page, origin: str, key, landing: str | None = None) -> bool:
    cookies = _cached_cookies(key)
    if not cookies:
        return False
    try:
        page.context.add_cookies(cookies)
        # Checking the session on the page the caller opens next saves a whole page load.
        open_page(page, landing or origin + "/my/courses.php", origin=origin)
        if page.locator(_SIGNED_IN).count():
            _touch(key)
            stats["reused"] += 1
            return True
    except Exception:  # an unusable session only means a normal sign-in follows
        pass
    with _lock:
        _sessions.pop(key, None)
    try:
        page.context.clear_cookies()
    except Exception:
        pass
    stats["reuse_failed"] += 1
    return False


def sign_in(page, *, host: str, identity, fresh: bool = False, landing: str | None = None,
            lean: bool = False) -> str:
    """Sign in, or reuse this account's session. With `landing`, a reused session is checked on
    that page of the same space and the page stays open there. `lean` skips images, media and
    fonts, which only cost time to a reader that never looks at them."""
    origin = origin_for(host)
    if landing is not None and not landing.startswith(origin + "/"):
        raise MoodleSourceError("The selected Moodle page is unavailable.")

    def guard(route):
        # Leave other UACH spaces untouched even if this site redirects or uses shared assets.
        request = route.request
        if not request.url.startswith(origin + "/") or (lean and request.resource_type in _HEAVY):
            return route.abort()
        return route.continue_()

    page.route("**/*", guard)
    key = _key(host, identity)
    if not fresh and _reuse(page, origin, key, landing):
        return origin
    login = origin + "/login/index.php"
    open_page(page, login, origin=origin)
    form = page.locator("form:has(input[name=logintoken])")
    if form.count() != 1 or form.evaluate("form => form.action") != login:
        raise MoodleSourceError("The selected space did not show its Moodle sign-in form.")
    response = page.request.post(
        login, form={"username": identity.username, "password": identity.password,
                     "logintoken": form.locator("[name=logintoken]").input_value()},
        max_redirects=0, timeout=25000,
    )
    if response.status >= 500:
        raise MoodleUnavailable("The selected Moodle page is unavailable.")
    if response.status >= 400:
        raise MoodleSourceError("The selected Moodle space refused the sign-in request.")
    open_page(page, origin + "/my/courses.php", origin=origin)
    if not page.locator(_SIGNED_IN).count():
        raise SignInRefused("Moodle sign-in failed. Check the saved password and selected space.")
    stats["signed_in"] += 1
    try:
        _remember(key, page.context.cookies(origin + "/"))
    except Exception:  # a cache that cannot store only costs the next job a sign-in
        pass
    return origin


def enrolled_courses(page, *, origin: str) -> list[dict]:
    sesskey = page.evaluate("window.M?.cfg?.sesskey")
    if not sesskey:
        raise MoodleSourceError("Moodle did not provide an authenticated course list.")
    courses = []
    offset = 0
    while True:
        response = page.request.post(
            origin + "/lib/ajax/service.php", params={"sesskey": sesskey, "info": _CATALOG_METHOD},
            data=[{"index": 0, "methodname": _CATALOG_METHOD, "args": {
                "offset": offset, "limit": 50, "classification": "all", "sort": "fullname asc",
            }}], max_redirects=0, timeout=25000,
        )
        try:
            result = response.json()[0] if response.ok else {}
            data = result["data"]
            batch = data["courses"]
            next_offset = data["nextoffset"]
            if result.get("error") or not isinstance(batch, list) or not isinstance(next_offset, int):
                raise ValueError
        except (KeyError, IndexError, TypeError, ValueError):
            raise MoodleSourceError("Moodle could not return the course list.") from None
        courses.extend(batch)
        if next_offset <= offset:
            if batch:
                raise MoodleSourceError("Moodle returned an incomplete course list.")
            return courses
        offset = next_offset


def _at_course(page, idc: str) -> bool:
    url = urlsplit(page.url)
    return url.path == "/course/view.php" and parse_qs(url.query).get("id") == [str(int(idc))]


def open_course(page, *, host: str, idc: str, identity, fresh: bool = False, lean: bool = False) -> str:
    course = f"{origin_for(host)}/course/view.php?id={int(idc)}"
    origin = sign_in(page, host=host, identity=identity, fresh=fresh, landing=course, lean=lean)
    if not _at_course(page, idc):
        open_page(page, course, origin=origin)
    if not _at_course(page, idc):
        raise MoodleSourceError("Moodle did not open the selected course.")
    return origin
