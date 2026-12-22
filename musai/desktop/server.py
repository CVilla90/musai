"""The desktop app's own web server: only this computer, only this program's window.

MUS+AI's pages can act in Moodle as the professor, so another program or a website open in their
normal browser must never reach them. Each start makes a new secret key; the window presents it
once, gets a cookie, and nothing without that cookie is answered. The Host check stops a website
that points its own name at this computer.
"""

import base64
import json
import secrets
import socket
import threading
import time

from musai import paths
from musai.config import settings
from musai.desktop import identity

COOKIE = "musai_launch"
OPEN = "/desktop/open"
_FLAGS = b"; Path=/; HttpOnly; SameSite=Strict"


class Lock:
    """The outermost layer: the right Host and this start's key, or nothing."""

    def __init__(self, app, key: str, port: int):
        self.app, self.key, self.host = app, key, f"127.0.0.1:{port}"

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})
        headers = {name.decode("latin1").lower(): value.decode("latin1") for name, value in scope["headers"]}
        if headers.get("host") != self.host:
            return await self._answer(send, 421)
        if scope["path"] == OPEN:
            offered = scope.get("query_string", b"").decode("latin1").removeprefix("k=")
            if secrets.compare_digest(offered.encode(), self.key.encode()):
                return await self._answer(send, 303, self._welcome())
        cookies = dict(part.strip().split("=", 1) for part in headers.get("cookie", "").split(";") if "=" in part)
        if not secrets.compare_digest(cookies.get(COOKIE, "").encode(), self.key.encode()):
            return await self._answer(send, 403)
        await self.app(scope, receive, send)

    def _welcome(self) -> list:
        headers = [(b"location", b"/"), (b"set-cookie", f"{COOKIE}={self.key}".encode() + _FLAGS)]
        who = identity.current()
        if who:
            headers.append((b"set-cookie", session_cookie(who)))
        return headers

    @staticmethod
    async def _answer(send, status: int, headers=()) -> None:
        body = b"" if status == 303 else b"MUS+AI only answers its own window."
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"cache-control", b"no-store"), *headers]})
        await send({"type": "http.response.body", "body": body})


def session_cookie(who: dict) -> bytes:
    """The same signed session the web app gives after Google's sign-in."""
    from itsdangerous import TimestampSigner

    from musai.web.auth import SESSION_COOKIE

    user = identity.session_user(who)
    signed = TimestampSigner(settings.session_secret).sign(base64.b64encode(json.dumps({"user": user}).encode()))
    return f"{SESSION_COOKIE}=".encode() + signed + b"; Path=/; HttpOnly; SameSite=Lax"


def _listen(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: nobody else may share the port
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        sock.close()
        raise
    return sock


def open_port() -> socket.socket:
    """The port of the last start when it is free, since the pages keep the theme and pinned columns
    per address. Otherwise any free one, remembered for next time."""
    remembered = paths.DATA / "port.txt"
    try:
        return _listen(int(remembered.read_text(encoding="ascii")))
    except (OSError, ValueError, OverflowError):
        pass
    sock = _listen(0)
    remembered.write_text(str(sock.getsockname()[1]), encoding="ascii")
    return sock


class Server:
    def __init__(self):
        self.key = secrets.token_urlsafe(32)
        self._server = None

    def start(self, app) -> None:
        """Serve `app` from a background thread. Returns once it answers."""
        import uvicorn

        sock = open_port()
        self.address = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self._server = uvicorn.Server(uvicorn.Config(
            Lock(app, self.key, sock.getsockname()[1]), log_config=None, access_log=False, server_header=False))
        thread = threading.Thread(target=self._server.run, kwargs={"sockets": [sock]}, name="musai-server", daemon=True)
        thread.start()
        while not self._server.started:
            if not thread.is_alive():
                raise RuntimeError("MUS+AI's local server did not start.")
            time.sleep(0.02)

    @property
    def door(self) -> str:
        """The address that lets this program's window in. Never written to a log or shown."""
        return f"{self.address}{OPEN}?k={self.key}"

    def stop(self) -> None:
        """The pages still being answered get up to five seconds to finish."""
        if self._server is not None:
            self._server.should_exit = True
            until = time.monotonic() + 5
            while self._server.server_state.tasks and time.monotonic() < until:
                time.sleep(0.02)
