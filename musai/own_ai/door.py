"""The app's side: who may ask, one question at a time, and a line in the log for each.

Off until the professor turns it on in Settings, This computer. While it is off, no port is open and no key exists.
Everything is looked at again for each question: who is signed in to MUS+AI with Google (and still approved), whether the
connection is theirs, and whether the owner allows it. Signing out, a ban or the switch in Admin count at once.

There is no Admin behind this door, not even the owner's: Admin lives in the cloud, with its own password.
"""

import json
import logging
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from sqlmodel import Session, select

from musai import audit, paths, professors, switches
from musai.db import engine
from musai.models import AuditLog
from musai.own_ai import catalog, channel

_log = logging.getLogger("uvicorn.error")
READ, REFUSED = "own_ai.read", "own_ai.refused"
#: Questions a minute, and at once. A person's AI asks a few; one that got stuck asks hundreds.
A_MINUTE, AT_ONCE = 60, 6

OFF = "The connection for the professor's own AI is off in MUS+AI. They can turn it on in Settings, This computer."
SIGNED_OUT = "Nobody is signed in to MUS+AI on this computer, or their access isn't active. Ask the professor to open MUS+AI."
ANOTHER = "Another professor is signed in to MUS+AI now. They have to turn on their own connection in Settings, This computer."
NOT_OFFERED = "Using MUS+AI with your own AI isn't available for this account."
TOO_MANY = "Too many questions in a minute. Wait a minute, and ask for less at a time."
TOO_LONG = "The answer is too long. Ask for one group, one period or one activity."
FAILED = "MUS+AI could not read this now. Try again in a moment."


class No(Exception):
    """A refusal: a short name for the log, and the sentence for the AI."""

    def __init__(self, why: str, text: str):
        super().__init__(why)
        self.why, self.text = why, text


# ── whose connection it is ───────────────────────────────────────────────────

def saved() -> dict:
    from musai.desktop import keys

    try:
        value = json.loads(keys.read(channel.ENTRY) or "{}")
        return value if isinstance(value, dict) and {"email", "key", "port"} <= set(value) else {}
    except ValueError:
        return {}


def allowed() -> bool:
    """What the cloud said about this account at the last check-in. Without an answer, only the owner."""
    from musai.desktop import account

    told = account.told()
    return switches.own_ai_for(told.get("own_ai"), owner=told.get("owner") is True)


def _who(connection: dict) -> tuple[int, str]:
    """`(the professor's id, their address)`, or `No`. Never what the caller says: what MUS+AI knows."""
    from musai.desktop import identity

    who = identity.current()
    if who is None:
        raise No("signed_out", SIGNED_OUT)
    if who["email"] != connection["email"]:
        raise No("another_professor", ANOTHER)
    if not allowed():
        raise No("not_offered", NOT_OFFERED)
    with Session(engine) as sess:  # the id of the address just checked: signing in as another right now changes nothing
        return professors.get_or_create(sess, email=who["email"]).id, who["email"]


# ── one question ─────────────────────────────────────────────────────────────

_times: deque = deque()
_guard = threading.Lock()


def _too_many() -> bool:
    now = time.monotonic()
    with _guard:
        while _times and now - _times[0] > 60:
            _times.popleft()
        if len(_times) >= A_MINUTE:
            return True
        _times.append(now)
        return False


def _write(action: str, actor: str, detail: dict) -> None:
    """Which tool and which group. Never what was answered, a student or a word of the question."""
    try:
        with Session(engine) as sess:
            audit.log(sess, action, actor=actor, dry_run=False, detail=detail)
            sess.commit()
    except Exception as error:
        _log.error("own AI: a question could not be written down (%s)", type(error).__name__)


def answer(connection: dict, request) -> dict:
    """`{"ok", "text"}` for one question that came with the right key."""
    from musai.own_ai import reading

    actor = connection["email"]
    try:
        if _too_many():
            raise No("too_many", TOO_MANY)
        professor_id, actor = _who(connection)
        tool = catalog.BY_NAME.get(request.get("tool")) if isinstance(request, dict) and isinstance(request.get("tool"), str) else None
        if tool is None:
            raise No("unknown_tool", "MUS+AI has no such tool.")
        try:
            arguments = catalog.checked(tool, request.get("arguments"))
        except ValueError as error:
            raise No("arguments", str(error)) from None
    except No as no:
        if no.why != "too_many" or _first_refusal():
            _write(REFUSED, actor, {"why": no.why})
        return {"ok": False, "text": no.text}
    _write(READ, actor, {"tool": tool.name, **({"group": arguments["group_code"][:40]} if arguments.get("group_code") else {})})
    try:
        with audit.acting_as(actor):
            found = reading.run(professor_id, tool.name, arguments)
        text = json.dumps(found, ensure_ascii=False, default=str)
    except Exception as error:  # never the error's own words: they can carry a student's name or an address
        _log.warning("own AI: %s failed (%s)", tool.name, type(error).__name__)
        return {"ok": False, "text": FAILED}
    if len(text.encode()) > channel.MOST_ANSWERED - 1024:
        return {"ok": False, "text": TOO_LONG}
    return {"ok": not (isinstance(found, dict) and set(found) == {"error"}), "text": text}


_told_at = -60.0


def _first_refusal() -> bool:
    """One line a minute for an AI that keeps asking after the limit, and for a wrong key."""
    global _told_at
    with _guard:
        if time.monotonic() - _told_at < 60:
            return False
        _told_at = time.monotonic()
        return True


# ── the open port ────────────────────────────────────────────────────────────

class Door:
    def __init__(self, connection: dict, sock):
        self.connection, self.sock, self.on = connection, sock, True
        self._places = threading.BoundedSemaphore(AT_ONCE)
        threading.Thread(target=self._listen, name="musai-own-ai", daemon=True).start()

    def _listen(self) -> None:
        while True:
            try:
                caller, _ = self.sock.accept()
            except OSError:
                return  # closed
            if not self._places.acquire(blocking=False):
                caller.close()
                continue
            threading.Thread(target=self._serve, args=(caller,), name="musai-own-ai-question", daemon=True).start()

    def _serve(self, caller) -> None:
        try:
            with caller:
                request = channel.welcome(caller, self.connection["key"])
                told = answer(self.connection, request)
                if self.on:  # turned off while it was being read: it stays here
                    channel.send(caller, told, channel.MOST_ANSWERED)
        except channel.Stranger:
            if _first_refusal():
                _write(REFUSED, self.connection["email"], {"why": "wrong_key"})
        except (channel.Closed, OSError, ValueError):
            pass  # not our helper, or it left
        except Exception as error:
            _log.error("own AI: a question failed (%s)", type(error).__name__)
        finally:
            self._places.release()

    def close(self) -> None:
        self.on = False
        self.sock.close()


_door: Door | None = None
_changing = threading.RLock()


def begin() -> bool:
    """When the app opens: listen if this was left on. The port is the last one when it is free."""
    global _door
    from musai.desktop import keys
    from musai.desktop.server import _listen

    with _changing:
        close()
        connection = saved()
        if not connection or paths.MODE != paths.DESKTOP:
            return False
        try:
            sock = _listen(int(connection["port"]))
        except (OSError, OverflowError, ValueError, TypeError):
            sock = _listen(0)
        connection["port"] = sock.getsockname()[1]
        if connection != saved() and not keys.write(channel.ENTRY, json.dumps(connection)):
            sock.close()
            return False
        sock.listen(AT_ONCE)
        _door = Door(connection, sock)
        return True


def close() -> None:
    global _door
    with _changing:
        if _door is not None:
            _door.close()
            _door = None


def turn_on(email: str) -> bool:
    """A new key each time, so what had the old one is out."""
    from musai.desktop import keys

    with _changing:
        close()
        return keys.write(channel.ENTRY, json.dumps({"email": email, "key": channel.new_key(), "port": 0})) and begin()


def turn_off() -> bool:
    from musai.desktop import keys

    with _changing:
        close()
        return keys.write(channel.ENTRY, "")


# ── Settings ─────────────────────────────────────────────────────────────────

def program() -> list[str]:
    """What Claude starts."""
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).with_name("musai-mcp.exe"))]
    return [sys.executable, "-m", "musai.own_ai.helper"]


def card(email: str) -> dict:
    """What Settings shows: whether it is offered, on, the line to copy and the last questions."""
    connection = saved()
    with Session(engine) as sess:
        rows = sess.exec(select(AuditLog).where(
            AuditLog.actor == email, AuditLog.action.in_((READ, REFUSED)), AuditLog.created_at > datetime.utcnow() - timedelta(days=30))
            .order_by(AuditLog.id.desc()).limit(5)).all()
    from musai.semesters import campus_time

    last = []
    for row in rows:
        detail = json.loads(row.detail_json or "{}")
        tool = catalog.BY_NAME.get(detail.get("tool"))
        last.append({"when": f"{campus_time(row.created_at):%d/%m/%Y %H:%M}", "what": tool.title if tool else "", "group": detail.get("group", "")})
    mine = connection.get("email") == email
    return {"offered": allowed(), "on": mine and _door is not None, "last": last,
            "command": "claude mcp add --scope user musai -- " + " ".join(f'"{part}"' for part in program())}  # in quotes: a name with a space, and Git Bash
