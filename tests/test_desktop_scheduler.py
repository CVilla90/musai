"""Scheduled work on the desktop: asking first, "Later", light tasks and one task at a time."""

from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, select

from musai import jobs, switches
from musai.coursedates import late_windows, scheduled_grading
from musai.db import engine
from musai.desktop import control, preferences, scheduler as desk, win
from musai.models import (Activity, AppSetting, Course, JobRequest, LateActivityWindow, Partial, Professor,
                          ScheduledGradingRun)

HOUR = timedelta(hours=1)


@pytest.fixture
def world(monkeypatch, my_course):
    """A course with one period, two activities, and nothing scheduled. Work is recorded, not done."""
    professor_id, course_id = my_course
    did, awake = [], []
    monkeypatch.setattr(scheduled_grading, "_launch", lambda run_id: did.append(f"grade:{run_id}"))
    monkeypatch.setattr(late_windows, "check", lambda activity_id: did.append(f"late:{activity_id}"))
    monkeypatch.setattr(jobs, "has_live_job", lambda email: False)
    monkeypatch.setattr(win, "free_memory_mb", lambda: 4000)
    monkeypatch.setattr(win, "keep_awake", awake.append)
    made = []
    with Session(engine, expire_on_commit=False) as sess:
        for row in sess.exec(select(ScheduledGradingRun).where(ScheduledGradingRun.professor_id == professor_id)):
            sess.delete(row)
        for row in sess.exec(select(LateActivityWindow).where(LateActivityWindow.professor_id == professor_id)):
            sess.delete(row)
        partial = Partial(course_id=course_id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        sess.add(partial)
        sess.flush()
        activities = [Activity(course_id=course_id, partial_id=partial.id, name=f"Essay {n}", moodle_cmid=str(7700 + n),
                               moodle_modname="assign", category="homework") for n in (1, 2)]
        sess.add_all(activities)
        sess.commit()
        made += [partial, *activities]

    class World:
        partial_id, activity_ids = partial.id, [activity.id for activity in activities]
        professor, course, log, sleepless = professor_id, course_id, did, awake

        @staticmethod
        def run(phase="original", due=-HOUR, count=2, sega=False, owner=professor_id):
            with Session(engine, expire_on_commit=False) as sess:
                row = ScheduledGradingRun(
                    course_id=course_id, partial_id=partial.id, professor_id=owner, phase=phase,
                    due_at=datetime.utcnow() + due, original_deadline=datetime.utcnow() + due, auto_sega=sega,
                    scope={"activities": [[n, str(n), "assign", "draft"] for n in range(count)]})
                sess.add(row)
                sess.commit()
                made.append(row)
                return row.id

        @staticmethod
        def late(index=0, due=-HOUR, closes=HOUR * 48, period=partial.id):
            with Session(engine, expire_on_commit=False) as sess:
                row = LateActivityWindow(
                    activity_id=activities[index].id, course_id=course_id, professor_id=professor_id, job_id=0,
                    scope={"period": period}, due_at=datetime.utcnow() + due, closes_at=datetime.utcnow() + closes,
                    base=80, check_at=datetime.utcnow() - HOUR)
                sess.add(row)
                sess.commit()
                return row.activity_id

    yield World
    with Session(engine) as sess:
        for row in sess.exec(select(LateActivityWindow).where(LateActivityWindow.course_id == course_id)):
            sess.delete(row)
        sess.commit()
        for row in reversed(made):
            found = sess.get(type(row), row.id)
            if found:
                sess.delete(found)
                sess.commit()
        choice = sess.get(AppSetting, preferences.KEY)
        if choice:
            sess.delete(choice)
        sess.commit()


@pytest.fixture
def app(world):
    asked = []
    made = desk.Scheduler(lambda: world.professor, ask=lambda: asked.append("ask"), stop_asking=lambda: asked.append("hide"))
    made.asked = asked
    return made


def test_grading_waits_for_the_professor_and_starts_only_what_they_saw(world, app):
    first = world.run()
    app.step()
    app.step()
    assert world.log == [] and app.asked == ["ask"]  # asked once, not at every look
    assert [task.key for task in app.waiting()] == [f"grade:{first}"]
    second = world.run(phase="extension", due=-HOUR / 2)  # came due after the window was drawn
    assert app.start_now([f"grade:{first}", f"grade:{second}", "grade:999999"]) == 1
    app.step()
    assert world.log == [f"grade:{first}"]
    assert [task.key for task in app.waiting()] == [f"grade:{second}"] and app.asked == ["ask", "ask"]


def test_later_asks_again_in_an_hour_and_the_task_stays_on_the_home_page(world, app, monkeypatch):
    run = world.run()
    app.step()
    app.later()
    app.step()
    assert app.asked == ["ask"] and [task.id for task in app.waiting()] == [run] and world.log == []

    class InAnHour(datetime):
        @classmethod
        def utcnow(cls):
            return datetime.utcnow() + HOUR + timedelta(minutes=1)

    monkeypatch.setattr(desk, "datetime", InAnHour)
    app.step()
    assert app.asked == ["ask", "ask"] and world.log == []
    restarted = desk.Scheduler(lambda: world.professor, ask=lambda: app.asked.append("new start"))
    restarted.step()
    assert app.asked[-1] == "new start"


def test_the_setting_turns_the_question_off(world, app):
    run = world.run()
    preferences.save(ask=False)
    app.step()
    assert world.log == [f"grade:{run}"] and app.asked == [] and app.waiting() == []


@pytest.mark.parametrize("free,asks", [(4000, False), (desk.LIGHT_FREE_MB, False), (999, True), (None, True)])
def test_opening_late_work_runs_alone_only_with_memory_to_spare(world, app, monkeypatch, free, asks):
    monkeypatch.setattr(win, "free_memory_mb", lambda: free)
    activity = world.late()
    app.step()
    assert world.log == ([] if asks else [f"late:{activity}"])
    assert app.asked == (["ask"] if asks else [])
    if not asks:
        assert world.sleepless[-2:] == [True, False]  # awake for the task, then free to sleep


def test_quitting_is_warned_while_late_work_opens(world, app, monkeypatch):
    seen = []
    monkeypatch.setattr(control, "scheduler", app)
    monkeypatch.setattr(jobs, "any_alive", lambda: False)
    monkeypatch.setattr(win, "free_memory_mb", lambda: 9000)
    monkeypatch.setattr(late_windows, "check", lambda _: seen.append(control.working()))
    world.late()
    app.step()
    assert seen == [True] and not control.working()


def test_late_work_waits_for_its_period_to_be_graded(world, app):
    world.run()
    world.late(0)
    app.step()
    assert world.log == [] and [task.kind for task in app.waiting()] == ["grade"]
    other = world.late(1, period=-1)  # another period: nothing to wait for
    app.step()
    assert world.log == [f"late:{other}"]


def test_nothing_starts_while_the_professor_has_work_running(world, app, monkeypatch):
    run = world.run()
    app.step()
    app.start_now([f"grade:{run}"])
    monkeypatch.setattr(jobs, "has_live_job", lambda email: True)
    app.step()
    assert world.log == [] and world.sleepless[-1] is True
    monkeypatch.setattr(jobs, "has_live_job", lambda email: False)
    app.step()
    assert world.log == [f"grade:{run}"]


def test_only_the_signed_in_professors_due_work_counts(world, app):
    with Session(engine) as sess:
        other = Professor(email="another.professor@uach.mx")
        sess.add(other)
        sess.commit()
        other_id = other.id
    try:
        theirs = world.run(owner=other_id)
        world.run(phase="extension", due=HOUR)  # mine, not due yet
        assert desk.due_tasks(world.professor) == []
        assert [task.id for task in desk.due_tasks(other_id)] == [theirs]
        signed_out = desk.Scheduler(lambda: None, ask=lambda: app.asked.append("ask"))
        assert signed_out.step() is False and app.asked == [] and world.log == []
    finally:
        with Session(engine) as sess:
            sess.delete(sess.get(ScheduledGradingRun, theirs))
            sess.commit()
            sess.delete(sess.get(Professor, other_id))
            sess.commit()


def test_a_run_a_restart_cut_off_goes_to_review_and_is_never_offered_again(world, app):
    run = world.run()
    with Session(engine) as sess:
        job = JobRequest(kind="activity_grading_queue", requested_by="professor@uach.mx", status="running",
                         created_at=datetime.utcnow() - 5 * HOUR)
        sess.add(job)
        sess.flush()
        row = sess.get(ScheduledGradingRun, run)
        row.state, row.job_id = "running", job.id
        sess.commit()
    app.step()
    with Session(engine) as sess:
        assert sess.get(ScheduledGradingRun, run).state == "needs_review"
    assert app.waiting() == [] and world.log == [] and app.asked == []


def test_the_window_closes_when_the_work_is_no_longer_due(world, app):
    run = world.run()
    app.step()
    with Session(engine) as sess:
        sess.get(ScheduledGradingRun, run).state = "cancelled"
        sess.commit()
    app.step()
    assert app.asked == ["ask", "hide"] and app.waiting() == []


def test_the_time_estimate_learns_from_the_professors_own_jobs(world):
    world.run(count=3, sega=True)
    task = desk.due_tasks(world.professor)[0]
    assert task.minutes == (3, 9) and task.sega and task.name == "Parcial 1"
    with Session(engine) as sess:
        email = sess.get(Professor, world.professor).email
        now = datetime.utcnow()
        rows = [JobRequest(kind="activity_grading_queue", requested_by=email, status="done", created_at=now - timedelta(minutes=8),
                           finished_at=now, params_json='{"activities": [1, 2]}') for _ in range(10)]
        sess.add_all(rows)
        sess.commit()
        assert desk.due_tasks(world.professor)[0].minutes == (12, 12)
        for row in rows:
            sess.delete(row)
        sess.commit()


def test_one_bad_look_does_not_end_the_scheduler(app, monkeypatch):
    looks = []

    def step():
        looks.append(1)
        if len(looks) == 1:
            raise RuntimeError("database is busy")
        app.stop()

    monkeypatch.setattr(app, "step", step)
    monkeypatch.setattr(desk, "PAUSE", 0.01)
    app.run()
    assert len(looks) == 2


def test_the_owners_switch_stops_scheduled_work_and_nothing_is_lost(world, app, monkeypatch):
    """Asked, approved or light: while the cloud says stop, nothing starts. Afterwards it asks again."""
    stopped = {switches.SCHEDULED}
    monkeypatch.setattr(switches, "on", lambda name: name not in stopped)
    run_id = world.run()
    stopped.clear()
    app.step()
    assert app.start_now([f"grade:{run_id}"]) == 1
    stopped.add(switches.SCHEDULED)
    world.late(index=1, period=None)
    assert app.step() is False and world.log == [] and app.waiting() == []
    stopped.clear()
    app.step()
    assert f"grade:{run_id}" not in world.log and [task.id for task in app.waiting() if task.kind == desk.GRADE] == [run_id]
