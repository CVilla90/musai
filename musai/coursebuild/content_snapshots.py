"""A short-lived copy of each course's Moodle snapshot for the Course Assistant.

Reading a course means signing in and fetching several Moodle pages: seconds on a small server.
The Assistant reads the course when its page opens (`warm`), so a request typed a moment later goes
straight to Gemini. The copy only feeds the proposal: approving always reads Moodle again and
refuses when the course changed in between (`review["before"]`), so a stale copy can cost a retry
but never a wrong write. Any write through the Assistant drops the course's copies.

Process-local, like the Moodle session cache in `moodle_direct`: production runs one instance.
"""

import logging
import threading
import time
from copy import deepcopy

log = logging.getLogger(__name__)

#: Short on purpose: a professor may change the course in Moodle by hand. The page re-warms a copy
#: older than half of this while the professor types.
TTL_S = 120
#: How long a request waits for a read already in flight before reading Moodle itself.
WAIT_S = 45

_entries: dict[tuple, dict] = {}
_inflight: dict[tuple, threading.Event] = {}
_lock = threading.Lock()
stats = {"hits": 0, "misses": 0, "warmed": 0, "warm_failed": 0}


def key(owner: str, course_id: int, host: str, *, authoring: bool, pilot: bool) -> tuple:
    """What a snapshot depends on: who reads it, which course and space, and what they may author."""
    return owner.casefold(), int(course_id), host, bool(authoring), bool(pilot)


def get(key: tuple, *, wait: bool = True) -> dict | None:
    """A fresh copy `{"snapshot", "chooser"}`, waiting for a read already in flight; None otherwise."""
    with _lock:
        pending = _inflight.get(key)
    if pending is not None and wait:
        pending.wait(WAIT_S)
    with _lock:
        entry = _entries.get(key)
        if entry and time.monotonic() - entry["at"] <= TTL_S:
            stats["hits"] += 1
            return {"snapshot": deepcopy(entry["snapshot"]), "chooser": deepcopy(entry["chooser"]),
                    "age_s": round(time.monotonic() - entry["at"], 1)}
        _entries.pop(key, None)
        stats["misses"] += 1
        return None


def put(key: tuple, snapshot: dict, chooser: dict | None = None) -> None:
    with _lock:
        _entries[key] = {"at": time.monotonic(), "snapshot": deepcopy(snapshot), "chooser": deepcopy(chooser)}


def forget(course_id: int | None = None) -> int:
    """Drop every copy of one course (any professor), or all of them."""
    with _lock:
        doomed = [k for k in _entries if course_id is None or k[1] == int(course_id)]
        for k in doomed:
            _entries.pop(k, None)
        return len(doomed)


def warm(key: tuple, read) -> bool:
    """Read the course in the background unless a fresh copy exists or a read is already running.

    `read()` returns `(snapshot, chooser)`. Failures are only logged: the professor's own request
    reads Moodle again and reports any problem in words.
    """
    with _lock:
        entry = _entries.get(key)
        if key in _inflight or (entry and time.monotonic() - entry["at"] <= TTL_S / 2):
            return False
        done = _inflight[key] = threading.Event()

    def run():
        try:
            snapshot, chooser = read()
            put(key, snapshot, chooser)
            stats["warmed"] += 1
        except Exception as exc:  # noqa: BLE001 - background warm-up; the real request reports errors
            stats["warm_failed"] += 1
            log.info("Course Assistant warm-up skipped: %s", type(exc).__name__)
        finally:
            with _lock:
                _inflight.pop(key, None)
            done.set()

    threading.Thread(target=run, name="musai-assistant-warm", daemon=True).start()
    return True
