"""The Course Assistant's short-lived course copies (task 18, December 14, 2026)."""

import threading
import time

from musai.coursebuild import content_snapshots as cs

KEY = cs.key("Profesor@UACH.mx", 7, "capacitacion.uach.mx", authoring=True, pilot=False)
SNAPSHOT = {"format": "onetopic", "sections": [{"id": "1", "name": "Week 1"}], "quizzes": []}


def settle():
    deadline = time.monotonic() + 5
    while cs._inflight and time.monotonic() < deadline:
        time.sleep(0.01)


def test_a_copy_is_private_fresh_and_returned_as_a_copy(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(cs.time, "monotonic", lambda: clock[0])
    cs.put(KEY, SNAPSHOT, {"quiz": "Quiz"})
    first = cs.get(KEY)
    first["snapshot"]["sections"].clear()
    assert cs.get(KEY)["snapshot"] == SNAPSHOT and cs.get(KEY)["chooser"] == {"quiz": "Quiz"}
    # Another professor, another course or other authoring rights never share it.
    assert cs.get(cs.key("other@uach.mx", 7, "capacitacion.uach.mx", authoring=True, pilot=False)) is None
    assert cs.get(cs.key("profesor@uach.mx", 7, "capacitacion.uach.mx", authoring=False, pilot=False)) is None
    clock[0] += cs.TTL_S + 1
    assert cs.get(KEY) is None and KEY not in cs._entries


def test_forget_drops_every_copy_of_one_course():
    other = cs.key("other@uach.mx", 7, "capacitacion.uach.mx", authoring=False, pilot=False)
    elsewhere = cs.key("profesor@uach.mx", 8, "capacitacion.uach.mx", authoring=True, pilot=False)
    for key in (KEY, other, elsewhere):
        cs.put(key, SNAPSHOT)
    assert cs.forget(7) == 2
    assert cs.get(KEY) is None and cs.get(other) is None and cs.get(elsewhere) is not None


def test_warming_reads_once_and_a_request_waits_for_it():
    release = threading.Event()
    reads = []

    def read():
        reads.append(1)
        release.wait(5)
        return SNAPSHOT, None

    assert cs.warm(KEY, read) is True
    assert cs.warm(KEY, read) is False  # already reading
    threading.Timer(0.1, release.set).start()
    assert cs.get(KEY)["snapshot"] == SNAPSHOT  # waited for the read in flight
    settle()
    assert cs.warm(KEY, read) is False  # fresh enough
    assert reads == [1]


def test_a_failed_warm_up_leaves_nothing_behind():
    def read():
        raise RuntimeError("Moodle is down")

    cs.warm(KEY, read)
    settle()
    assert cs.get(KEY) is None and not cs._inflight
