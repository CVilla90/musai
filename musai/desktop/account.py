"""The professor's sign-in, kept on this computer and checked with the cloud.

Google signs people in only from a normal browser. `begin` opens it and listens on a port of this
computer for the one-time code the cloud sends back. What is kept, in Windows Credential Manager, is
this computer's own key and the last answer about the professor. The app works without internet for
`GRACE` after its last check-in.
"""

import base64
import hashlib
import html
import json
import logging
import secrets
import ssl
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from musai.config import settings
from musai.desktop import keys, updates
from musai import switches
from musai.semesters import today_local
from musai.version import VERSION

GRACE = 7 * 24 * 3600
CHECK_EVERY = 6 * 3600
#: While the professor waits to get in: often at first, then every hour, so the cloud can sleep.
WAITING_EVERY, WAITING_FOR = 5 * 60, 3600
#: A little longer than the cloud's own limit (`routes_app.SIGN_IN_LIMIT`): past it, the browser explains.
WAIT_FOR_BROWSER = 11 * 60
_log = logging.getLogger("uvicorn.error")
_guard = threading.RLock()
_saved: dict | None = None
_loaded = False
_attempt = None


# ── what this computer remembers ─────────────────────────────────────────────

def _read() -> dict | None:
    global _saved, _loaded
    with _guard:
        if not _loaded:
            try:
                _saved = json.loads(keys.ask(keys.ACCOUNT) or "null")
            except keys.Refused:
                return None  # Windows did not answer: the next look asks again
            except ValueError:
                _saved = None
            _loaded = True
        return _saved


def _keep(value: dict | None) -> bool:
    """Remember, or forget with None. In memory too, so a refusal by Windows only costs the next start."""
    global _saved, _loaded
    with _guard:
        _saved, _loaded = value, True
        return keys.write(keys.ACCOUNT, json.dumps(value) if value else "")


def status() -> str:
    """"signed_out", "pending" (waiting for approval, or removed), "offline" (too long without a
    check-in), "outdated" (the owner asks for a newer version) or "ok"."""
    saved = _read()
    if not saved:
        return "signed_out"
    if saved.get("access") != "approved":
        return "pending"
    if switches.too_old(VERSION, saved.get("minimum", "")):
        return "outdated"
    age = time.time() - saved.get("checked", 0)
    return "ok" if -86400 < age < GRACE else "offline"  # a clock turned back buys no time


def signed_in() -> dict | None:
    return {name: _read().get(name, "") for name in ("email", "name", "picture")} if status() == "ok" else None


def email() -> str:
    return (_read() or {}).get("email", "")


def told() -> dict:
    """The cloud's last answer: `off` (stopped features), `minimum`, `release`, `owner`, `own_ai`."""
    return _read() or {}


# ── talking to the cloud ─────────────────────────────────────────────────────

INTERNET, SERVER, CERTIFICATE = "internet", "server", "certificate"


class Unreachable(RuntimeError):
    """`why`: nothing answered (`INTERNET`), our server has a problem (`SERVER`), or Windows did not trust who
    answered (`CERTIFICATE`)."""

    def __init__(self, text: str, why: str = INTERNET):
        super().__init__(text)
        self.why = why


#: What the professor reads for each.
WHY = {INTERNET: "MUS+AI's server didn't answer. Check your internet connection and try again.",
       SERVER: "MUS+AI's server has a problem now. It isn't your internet or your account. Try again in a few minutes.",
       CERTIFICATE: "Windows didn't trust the connection to MUS+AI's server. Check this computer's date and time, and that "
                    "its antivirus or network isn't blocking MUS+AI."}
_trouble = ""
_checking = 0


def _untrusted(error: BaseException | None) -> bool:
    while error is not None and not isinstance(error, ssl.SSLCertVerificationError):
        error = error.__cause__ or error.__context__
    return error is not None


def trouble() -> str:
    """Why the last check-in failed, in the words the professor reads. "" when it worked."""
    return WHY.get(_trouble, "")


def checking() -> bool:
    return _checking > 0


def call(path: str, body: dict, *, key: str = "", timeout: float = 30) -> tuple[int, dict]:
    """`(status, answer)`. The cloud sleeps when nobody uses it, so a short ping wakes it first."""
    import httpx

    try:
        with httpx.Client(base_url=settings.cloud_url, timeout=30) as client:
            awake = client.get("/health")
            awake.raise_for_status()
            if not isinstance(awake.json(), dict):  # a hotel's or a school's own page, not our server
                raise ValueError
            answer = client.post(path, json=body, timeout=timeout,
                                 headers={"Authorization": f"Bearer {key}"} if key else {})
        return answer.status_code, answer.json() if answer.status_code == 200 else {}
    except (httpx.HTTPError, ValueError) as error:
        why = (SERVER if isinstance(error, httpx.HTTPStatusError) else
               CERTIFICATE if _untrusted(error) else INTERNET)
        raise Unreachable(type(error).__name__, why) from None


_heard_at = float("-inf")
#: The cloud sleeps after about 15 quiet minutes.
AWAKE = 10 * 60


#: `status()` in the words of `ai.refusals`.
NO_AI = {"signed_out": "signed_out", "pending": "not_approved", "outdated": "outdated", "offline": "offline"}


def for_ai() -> tuple[str, str]:
    """(this computer's key, why there is none), with the cloud awake."""
    import httpx

    now = status()
    if now != "ok":
        return "", NO_AI.get(now, "offline")
    if time.monotonic() - _heard_at > AWAKE:
        try:
            httpx.get(f"{settings.cloud_url}/health", timeout=30).raise_for_status()
        except httpx.HTTPError:
            return "", "offline"
    return _read()["key"], ""


def heard(answer) -> None:
    """Every answer from the relay: the credit left, and whether this account still counts."""
    global _heard_at
    _heard_at = time.monotonic()
    told = answer.headers.get("x-musai-credit", "").split(":")
    saved = _read()
    if saved and len(told) == 3 and told[1].isdecimal() and told[2].isdecimal():
        saved["credit"] = [told[0], int(told[1]), int(told[2])]  # written down at the next check-in
        saved["credit_day"] = today_local().isoformat()
    if answer.status_code in (401, 403):
        check_soon()


_asked_at = float("-inf")


def check_soon(*, every: float = 0) -> None:
    """A check-in without making anyone wait; with `every`, at most one in that many seconds."""
    if _due(every):
        threading.Thread(target=check_in, name="musai-recheck", daemon=True).start()


def check_now(*, every: float) -> None:
    """The same, waiting for the answer: for someone about to be told no."""
    if _due(every):
        check_in()


def _due(every: float) -> bool:
    global _asked_at
    with _guard:
        due = time.monotonic() - _asked_at >= every
        if due:
            _asked_at = time.monotonic()
        return due


def credit() -> dict:
    """What the cloud last said. A new usage month since then starts full, before the cloud says so."""
    from musai.metering import usage_month

    saved = _read() or {}
    state, pct, grant = saved.get("credit") or ("ok", 100, 0)
    if saved.get("credit_day", "") < usage_month()[0].isoformat():
        state, pct = "ok", 100
    return {"state": state, "pct_left": pct, "grant_micro_usd": grant}


def _accept(answer: dict, key: str, *, since: int | None = None) -> None:
    """`since`: when this sign-in happened. What this computer did before is not its to report."""
    _keep({"key": key, "checked": time.time(), "access": answer["access"],
           "credit": answer.get("credit"), "credit_day": today_local().isoformat(), "since": since or (_read() or {}).get("since"),
           **{name: answer.get(name) for name in ("off", "minimum", "release", "owner", "own_ai", "read")}, "email": answer["email"],
           "name": answer["name"][:150], "picture": answer["picture"] if len(answer["picture"]) < 300 else ""})


def _report(saved: dict) -> dict:
    """What happened here since the last check-in. A problem reading it never stops the check-in."""
    if saved.get("access") != "approved" or not saved.get("read"):
        return {}
    try:
        from musai import use_counts
        from musai.desktop import report

        since = datetime.utcfromtimestamp(saved["since"]) if saved.get("since") else None
        return {**report.batch(*saved["read"], email=saved["email"], since=since),
                "use": use_counts.totals(saved["email"], since=since)}
    except Exception as error:
        _log.warning("the report could not be prepared (%s)", type(error).__name__)
        return {}


def check_in() -> str:
    """Ask the cloud again. Without internet nothing changes. Returns `status()`."""
    global _trouble, _checking
    saved = _read()
    if saved:
        with _guard:
            _checking += 1
        try:
            report = _report(saved)
            code, answer = call("/app/checkin", {"version": VERSION, **report}, key=saved["key"])
            if report and code not in (200, 401):  # a report the cloud can't take never costs the professor the app
                _log.warning("check-in: the cloud refused the report (%s)", code)
                code, answer = call("/app/checkin", {"version": VERSION}, key=saved["key"])
        except Unreachable as error:
            _log.info("check-in: the cloud did not answer (%s)", error)
            _trouble = error.why
        else:
            _trouble = "" if code in (200, 401) else SERVER
            with _guard:
                if (_read() or {}).get("key") == saved["key"]:  # not signed out or in again meanwhile
                    if code == 200:
                        _accept(answer, saved["key"])
                    elif code == 401:
                        _keep(None)
        finally:
            with _guard:
                _checking -= 1
    return status()


def _next_look(waiting: float) -> float:
    """Seconds until the next check-in, after waiting this long to get in."""
    if status() not in ("pending", "offline"):
        return CHECK_EVERY
    return WAITING_EVERY if waiting < WAITING_FOR else 3600


def keep_checking(stopped) -> None:
    """While the app is open. `stopped` is an Event."""
    begun = time.monotonic()
    while True:
        try:
            check_in()
            updates.begin()
        except Exception as error:
            _log.warning("check-in failed (%s)", type(error).__name__)
        if stopped.wait(_next_look(time.monotonic() - begun)):
            return


def admin_address() -> str:
    """A link that opens the cloud's Admin once, for the owner. "" when the cloud says no."""
    code, answer = call("/app/admin-link", {}, key=(_read() or {}).get("key", ""))
    return f"{settings.cloud_url}/app/admin?ticket={answer['ticket']}" if code == 200 else ""


def sign_out_others() -> int | None:
    """Sign out this professor's other computers. How many there were, or None when the server didn't do it."""
    code, answer = call("/app/signout-others", {}, key=(_read() or {}).get("key", ""))
    return answer["computers"] if code == 200 else None


def sign_out() -> None:
    saved = _read()
    _keep(None)
    keys.use_gemini_of("")
    if saved:
        def tell():
            try:
                call("/app/signout", {}, key=saved["key"])
            except Unreachable:
                pass  # this computer already forgot its key
        threading.Thread(target=tell, name="musai-signout", daemon=True).start()


# ── signing in ───────────────────────────────────────────────────────────────

class Attempt:
    """One trip to the browser and back."""

    def __init__(self, finished=None, lang: str = ""):
        self.state, self.verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        self.step, self.error = "browser", ""
        self.finished = finished
        self._code = None
        attempt = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 5

            def do_GET(self):
                sent = parse_qs(urlsplit(self.path).query)
                ours = (urlsplit(self.path).path == "/signed-in" and secrets.compare_digest(
                    sent.get("state", [""])[0].encode(), attempt.state.encode()) and sent.get("code"))
                if ours:
                    attempt._code = sent["code"][0]
                self._say(200 if ours else 404)

            def _say(self, status):
                body = _PAGE.encode() if status == 200 else b""
                self.send_response(status)
                for name, value in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))),
                                    ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")):
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):  # the address holds the code
                pass

        self._door = HTTPServer(("127.0.0.1", 0), Handler)
        self._door.timeout = 1
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        self.address = f"{settings.cloud_url}/app/signin?" + urlencode(
            {"port": self._door.server_port, "state": self.state, "challenge": challenge, "lang": lang})

    def run(self) -> None:
        until = time.monotonic() + WAIT_FOR_BROWSER
        try:
            while self._code is None and self.step == "browser" and time.monotonic() < until:
                self._door.handle_request()
        finally:
            self._door.server_close()
        if self.step != "browser":  # cancelled
            return
        if self._code is None:
            self._fail("The sign-in took too long. Try again.")
            return
        self.step = "cloud"
        try:
            code, answer = call("/app/token", {"code": self._code, "verifier": self.verifier, "version": VERSION})
        except Unreachable as error:
            self._fail(WHY[error.why])
            return
        if self.step != "cloud":
            return
        if code != 200:
            self._fail("This sign-in expired. Try again." if code == 401 else WHY[SERVER])
            return
        _accept(answer, answer["key"], since=int(time.time()))
        _settle(answer["email"])
        updates.begin()  # a signed-out app never looks, and the next check-in can be six hours away
        self.step = "done"
        if self.finished is not None:
            self.finished()

    def _fail(self, error: str) -> None:
        self.error, self.step = error, "failed"

    def cancel(self) -> None:
        if self.step in ("browser", "cloud"):
            self.step = "cancelled"


def _settle(email: str) -> None:
    """What belongs to the professor and not to the computer: their own Gemini key, and being asked first."""
    from musai.desktop import preferences

    keys.use_gemini_of(email)
    try:
        preferences.belong_to(email)
    except Exception as error:  # the sign-in counts even if this can't be written down
        _log.warning("the choices of this computer could not be read (%s)", type(error).__name__)


def begin(finished=None, lang: str = "") -> bool:
    """Open the browser. A second press starts over. False when Windows has no browser to open."""
    global _attempt
    if _attempt is not None:
        _attempt.cancel()
    _attempt = Attempt(finished, lang)
    threading.Thread(target=_attempt.run, name="musai-signin", daemon=True).start()
    if not webbrowser.open(_attempt.address):
        _attempt._fail("Windows couldn't open your browser. Open one and try again.")
    return _attempt.step != "failed"


def progress() -> dict:
    return {"step": _attempt.step, "error": _attempt.error} if _attempt else {"step": "", "error": ""}


def both(english: str) -> str:
    from musai import i18n

    return "".join(f"<p>{html.escape(str(i18n.translate(english, language)))}</p>" for language in ("es", "en"))


_PAGE = ("<!doctype html><meta charset=utf-8><title>MUS+AI</title><style>body{font:18px/1.5 system-ui,sans-serif;"
         "display:grid;place-content:center;min-height:90vh;text-align:center;background:#fffbf2;color:#28201c}</style>"
         + both("You can close this page and go back to MUS+AI."))
