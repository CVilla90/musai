"""One change at a time in each Moodle course, and a job that is really working is never "dead" (review, December 22, 2026)."""
import threading
import time
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session

from musai import jobs
from musai.db import engine
from musai.models import JobRequest
from musai.web import routes_content, routes_transfer
from tests.test_restores_chat import OWNER, _ask, _checked, _post, restore_chat  # noqa: F401  (fixture)


@pytest.fixture
def working():
    """`work(course_id)`: a job that keeps changing that course until the test ends."""
    done, started = threading.Event(), []

    def work(course_id, kind="content_assistant", owner=OWNER):
        job = jobs.start(kind, owner=owner, params={"target": course_id}, writes=course_id,
                         work=lambda _: done.wait(20) and {"ok": True})
        started.append(job)
        return job

    yield work
    done.set()
    for job in started:
        deadline = time.monotonic() + 5
        while jobs.is_alive(job) and time.monotonic() < deadline:
            time.sleep(0.01)


def _end(job, owner=OWNER):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        row = jobs.get(job, owner=owner)
        if row["status"] in jobs.TERMINAL:
            return row
        time.sleep(0.01)
    pytest.fail("the job did not end")


def test_a_second_change_in_the_same_course_is_refused_before_it_starts(working):
    first, ran = working(990001), []
    assert jobs.course_busy(990001) and not jobs.course_busy(990001, but=first) and not jobs.course_busy(990002)
    refused = _end(jobs.start("course_dates", owner=OWNER, writes=990001, work=lambda _: ran.append(1) or {"ok": True}))
    assert refused["result"]["error"] == jobs.COURSE_BUSY and refused["result"]["refused"] and not ran
    other = _end(jobs.start("course_dates", owner=OWNER, writes=990002, work=lambda _: ran.append(2) or {"ok": True}))
    reading = _end(jobs.start("gradebook_import", owner=OWNER, work=lambda _: ran.append(3) or {"ok": True}))
    assert other["status"] == reading["status"] == "done" and ran == [2, 3]


def test_the_course_is_free_again_even_after_a_failure():
    def breaks(_):
        raise RuntimeError("Moodle went away")

    _end(jobs.start("course_dates", owner=OWNER, writes=990003, work=breaks))
    deadline = time.monotonic() + 5
    while jobs.course_busy(990003) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not jobs.course_busy(990003)
    with jobs.writing(990003, -7) as mine, jobs.writing(990003, -8) as second:
        assert mine and not second
    assert not jobs.course_busy(990003)


def _age(job, hours):
    with Session(engine) as sess:
        sess.get(JobRequest, job).created_at = datetime.utcnow() - timedelta(hours=hours)
        sess.commit()


def test_a_job_that_works_for_hours_still_counts_and_a_dead_one_does_not(working):
    job = working(990004, kind="course_restore")
    _age(job, 2)
    assert jobs.get(job, owner=OWNER)["stale"] is False
    assert jobs.running_for(OWNER, "course_restore", target=990004)["id"] == job
    assert jobs.has_live_job(OWNER)
    dead = jobs.create("course_restore", owner=OWNER, params={"target": 990005})
    _age(dead, 2)
    assert jobs.get(dead, owner=OWNER)["stale"] is True
    assert jobs.running_for(OWNER, "course_restore", target=990005) is None


def test_a_restore_waits_for_the_change_being_made_in_the_course(restore_chat, working):  # noqa: F811
    client, course_id, state, _folder = restore_chat
    job = _ask(client, course_id)
    _checked(client, course_id, job["id"])
    working(course_id, kind=routes_content.KIND + "_other")
    page = _post(client, course_id, job["id"], "run", phrase="RESTORE RST-TEST", safety="no")
    assert jobs.COURSE_BUSY in page.text and not state["restores"]
    check = routes_content._job(OWNER, course_id, job["id"])["result"]["restore"]
    assert not check.get("restore_job")
    assert routes_transfer.jobs.course_busy(course_id)
