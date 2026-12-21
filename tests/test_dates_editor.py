from datetime import datetime, timedelta
import json
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from musai.coursedates import editor, late_windows, scheduled_grading, store
from musai.db import engine
from musai.models import (Activity, Course, Enrollment, Grade, JobRequest, LateActivityWindow, Partial,
                          Professor, ScheduledGradingRun, Student)
from musai.web.app import app
from musai.web import routes_content, routes_course, routes_dates, routes_partial


def _course(my_course, sign_in):
    professor_id, parent_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        parent = sess.get(Course, parent_id)
        course = Course(professor_id=professor_id, semester_id=parent.semester_id, subject="Course Dates",
                        group_code="DATE-EDITOR", level=1, moodle_server="virtual3", moodle_course_id="117")
        sess.add(course)
        sess.flush()
        period = Partial(course_id=course.id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        sess.add(period)
        sess.flush()
        assignment = Activity(course_id=course.id, partial_id=period.id, name="Short essay", category="general",
                              moodle_modname="assign", moodle_cmid=11)
        exam = Activity(course_id=course.id, partial_id=period.id, name="First exam", category="exam",
                        moodle_modname="quiz", moodle_cmid=12)
        sess.add_all([assignment, exam])
        store.save_snapshot(sess, course.id, {
            "moodle_host": "virtual3.uach.mx", "idc": "117",
            "sections": [{"section": 8, "name": "Different week", "activities": [
                {"cmid": "11", "modname": "assign", "name": assignment.name},
                {"cmid": "12", "modname": "quiz", "name": exam.name},
            ]}],
        })
        return sign_in(TestClient(app, follow_redirects=False)), sess.get(Professor, professor_id), course, assignment


def test_preview_and_confirmation_use_mapped_activities_and_exact_minutes(my_course, sign_in, monkeypatch):
    monkeypatch.setattr(routes_dates.scheduled_work, "enabled", lambda sess=None: True)
    client, professor, course, _ = _course(my_course, sign_in)
    base = f"/courses/{course.id}/cronograma"
    assert "First day of classes" in client.get(base).text
    form = {"csrf": routes_dates._date_csrf(professor.id, course.id), "starts": "2096-08-13",
            "ends": "", "term": "semester", "exam_duration": "60", "exam_unit": "minute",
            "late_enabled": "yes", "late_duration": "2", "late_unit": "day", "late_base": "80"}
    launched = []
    monkeypatch.setattr(routes_dates.jobs, "launch", lambda job_id, *args, **kwargs: launched.append(job_id))
    preview = client.post(base + "/editor", data={**form, "action": "preview"})
    assert "Short essay" in preview.text and "First exam" in preview.text
    assert re.search(r'<details[^>]*>\s*<summary[^>]*>Partial 1', preview.text)
    assert not re.search(r'<details[^>]*\bopen\s*>', preview.text)
    assert 'name="period_PARCIAL 1_late_opens" value="2096-09-16T23:59"' in preview.text
    assert 'name="period_PARCIAL 1_late_ends" value="2096-09-18T23:59"' in preview.text
    assert 'name="period_PARCIAL 1_late_base" value="80"' in preview.text
    without_exam = client.post(base + "/editor", data={**form, "exam_duration": "0", "action": "preview"})
    assert "Exam dates left as they are" in without_exam.text
    review = client.post(base + "/editor", data={**form, "action": "review"})
    approval = re.search(r'name="approval" value="([^"]+)"', review.text)[1]
    assert "Confirm and apply" in review.text and not launched
    stale = client.post(base + "/editor", data={**form, "exam_duration": "30", "action": "confirm", "approval": approval})
    assert "Review the updated date plan" in stale.text and not launched
    result = client.post(base + "/editor", data={**form, "action": "confirm", "approval": approval})
    assert result.status_code == 303 and len(launched) == 1
    with Session(engine) as sess:
        terms, keys = editor.definitions(sess, course)
        timetable = editor.load(sess, course, terms)
        window = timetable.windows["PARCIAL 1"]
        assert timetable.ends == timetable.starts + timedelta(weeks=15, days=-1)
        assert window.exam_closes - window.exam_opens == timedelta(hours=1)
        plan, late, _ = editor.preview(sess, course, timetable, keys)
        assert [target.cmid for target in plan.writable] == ["11", "12"]
        assert list(late.values())[0]["close"] == (window.closes + timedelta(days=2)).isoformat()
        assert {change.field for target in plan.writable for change in target.changes} == {
            "allowsubmissionsfromdate", "duedate", "cutoffdate", "timeopen", "timeclose"}

    request = client.post(f"/courses/{course.id}/content-assistant/propose", data={
        "csrf": routes_content._csrf(professor.id, course.id),
        "prompt": "Open partial 1 on 2096-08-15 and finish it on 2096-09-02.",
    })
    assert "Activity preview" in request.text and "2096-08-15T00:00" in request.text
    settings_request = client.post(f"/courses/{course.id}/content-assistant/propose", data={
        "csrf": routes_content._csrf(professor.id, course.id),
        "prompt": "Dates: period=Partial 1; start=2096-08-15; end=2096-09-03; late=5 days; base=70",
    })
    assert "2096-09-03T23:59" in settings_request.text
    assert 'name="period_PARCIAL 1_late_base" value="70"' in settings_request.text
    assert len(launched) == 1


def test_late_grade_uses_confirmed_multiplier_and_note_is_visible(my_course, sign_in):
    client, professor, course, activity = _course(my_course, sign_in)
    with Session(engine) as sess:
        student = sess.exec(select(Student).where(Student.matricula == "90990")).first()
        if student is None:
            student = Student(matricula="90990", full_name="Student with note")
            sess.add(student)
            sess.flush()
        sess.add(Enrollment(course_id=course.id, student_id=student.id))
        sess.add(LateActivityWindow(activity_id=activity.id, course_id=course.id, professor_id=professor.id,
                                    job_id=1, state="open", base=80, due_at=datetime(2096, 10, 1, 18),
                                    opened_at=datetime(2096, 10, 1, 19), closes_at=datetime(2096, 10, 2, 18),
                                    check_at=datetime(2096, 10, 1, 19),
                                    scope={"cmid": "11", "course": "117", "host": "virtual3.uach.mx",
                                           "period": activity.partial_id}))
        sess.commit()
        value, note = late_windows.apply_score(course, activity, "2096-10-01T20:00:00Z", 90)
        assert value == 72 and "80%" in note
        assert late_windows.apply_score(course, activity, "2096-10-01T18:00:00Z", 90) == (90, "")
        sess.add(Grade(student_id=student.id, activity_id=activity.id, value=value, note=note))
        sess.commit()
    notes = client.get(f"/courses/{course.id}/grades?view=notes")
    assert "Short essay" in notes.text and "Student with note" in notes.text and "80%" in notes.text


def test_missing_on_time_mark_blocks_opening_and_zero_counts_as_captured():
    due = datetime(2096, 9, 2, 18)
    row = {"status": "submitted", "submitted_at": "2096-09-02T15:00:00Z", "email": "a123456@uach.mx",
           "current_grade": "0"}
    assert not late_windows.on_time_captured([row], set(), due)
    assert late_windows.on_time_captured([row], {"123456"}, due)
    assert not late_windows.on_time_captured([{**row, "submitted_at": ""}], {"123456"}, due)


def test_exam_suggestions_and_custom_late_times_are_independent(my_course, sign_in):
    client, professor, course, _ = _course(my_course, sign_in)
    base = f"/courses/{course.id}/cronograma"
    page = client.get(base).text
    assert re.search(r'name="suggest_exams"[^>]*>', page)
    assert "checked" not in re.search(r'name="suggest_exams"[^>]*>', page)[0]
    assert re.search(r'name="exam_days"[^>]*value="7"', page)
    assert 'name="period_PARCIAL 1_exam_opens" value=""' in page
    assert "Set a late policy for this period" not in page

    form = {"csrf": routes_dates._date_csrf(professor.id, course.id), "starts": "2096-09-01",
            "ends": "2096-12-14", "term": "semester", "exam_days": "7",
            "period_PARCIAL 1_opens": "2096-09-01T00:00", "period_PARCIAL 1_closes": "2096-10-05T23:59",
            "period_PARCIAL 1_exam_opens": "2096-10-03T10:01", "period_PARCIAL 1_exam_closes": "2096-10-03T11:02",
            "period_PARCIAL 1_late_enabled": "yes", "period_PARCIAL 1_late_inherits": "no",
            "period_PARCIAL 1_late_opens": "2096-10-08T09:00", "period_PARCIAL 1_late_ends": "2096-10-09T17:00",
            "period_PARCIAL 1_late_base": "75"}
    preview = client.post(base + "/editor", data={**form, "action": "preview"})
    assert "First exam" in preview.text and "2096-10-03 10:01" in preview.text
    assert 'name="period_PARCIAL 1_late_base" value="75"' in preview.text
    with Session(engine) as sess:
        definitions, keys = editor.definitions(sess, course)
        config = editor.parse(form, definitions)
        assert config.exam_minutes == 0 and config.windows["PARCIAL 1"].exam_opens.minute == 1
        _, late, _ = editor.preview(sess, course, config, keys)
        assert next(iter(late.values()))["opens"] == "2096-10-08T09:00:00"
        suggested = editor.parse({**form, "suggest_exams": "yes"}, definitions, recalculate=True)
        exam = suggested.windows["PARCIAL 1"]
        assert exam.exam_closes - exam.exam_opens == timedelta(days=7, minutes=-1)


def test_prefilled_late_dates_stay_suggestions_after_a_grading_base_edit(my_course, sign_in):
    _, _, course, _ = _course(my_course, sign_in)
    form = {"starts": "2096-09-01", "ends": "2096-12-14", "term": "semester", "exam_days": "7",
            "late_enabled": "yes", "late_base": "80",
            "period_EXAMEN FINAL ORDINARIO_opens": "2096-11-10T00:00",
            "period_EXAMEN FINAL ORDINARIO_closes": "2096-12-14T23:59",
            "period_EXAMEN FINAL ORDINARIO_late_enabled": "yes",
            "period_EXAMEN FINAL ORDINARIO_late_inherits": "no",
            "period_EXAMEN FINAL ORDINARIO_late_opens": "2096-12-14T23:59",
            "period_EXAMEN FINAL ORDINARIO_late_ends": "2096-12-14T23:59",
            "period_EXAMEN FINAL ORDINARIO_late_opens_suggested": "yes",
            "period_EXAMEN FINAL ORDINARIO_late_ends_suggested": "yes",
            "period_EXAMEN FINAL ORDINARIO_late_base": "75"}
    with Session(engine) as sess:
        definitions, _ = editor.definitions(sess, course)
        schedule = editor.parse(form, definitions)
        window = schedule.windows["EXAMEN FINAL ORDINARIO"]
        assert window.late.base == 75
        assert window.late.opens is None and window.late.ends is None
        assert window.late.availability(window.closes, schedule.ends) is None
        form["ends"] = "2096-12-16"
        expanded = editor.parse(form, definitions)
        window = expanded.windows["EXAMEN FINAL ORDINARIO"]
        assert window.late.availability(window.closes, expanded.ends)[1] == datetime(2096, 12, 16, 23, 59)


def test_scheduled_runs_use_the_original_sega_date_and_require_capture(my_course, sign_in, monkeypatch):
    _, professor, course, _ = _course(my_course, sign_in)
    from musai.automation import credentials, sega_writer

    form = {"starts": "2096-09-01", "ends": "2096-12-14", "term": "semester", "exam_days": "7",
            "suggest_exams": "yes", "late_enabled": "yes", "late_duration": "2", "late_unit": "day",
            "scheduled_grading": "yes", "auto_sega": "yes"}
    with Session(engine, expire_on_commit=False) as sess:
        definitions, keys = editor.definitions(sess, course)
        schedule = editor.parse(form, definitions)
        plan, late, _ = editor.preview(sess, course, schedule, keys)
        pending = scheduled_grading.planned_runs(sess, course, schedule, keys, plan, late)
        assert [entry["phase"] for entry in pending] == ["original", "extension"]
        assert pending[0]["original_deadline"] == pending[1]["original_deadline"]
        assert datetime.fromisoformat(pending[1]["due_at"]) - datetime.fromisoformat(pending[0]["due_at"]) == timedelta(days=2)
        store.save_settings(sess, course.id, date_editor=schedule.model_dump(mode="json"))
        scheduled_grading.arm(sess, course, pending, {activity.cmid for activity in plan.writable})
        sess.commit()
        original, extension = sess.exec(select(ScheduledGradingRun).where(
            ScheduledGradingRun.course_id == course.id).order_by(ScheduledGradingRun.due_at)).all()
    events = []
    monkeypatch.setattr(credentials, "resolve_for_professor",
                        lambda *args, **kwargs: SimpleNamespace(username="fixture", password="fixture"))
    monkeypatch.setattr(scheduled_grading.automatic, "run",
                        lambda *args, **kwargs: events.append("grading") or {
                            "ok": True, "activities": {"1": {"state": "moodle_captured"}}})
    monkeypatch.setattr(routes_course, "_gradebook_work",
                        lambda *args, **kwargs: events.append("capture failed") or {"ok": False})
    monkeypatch.setattr(routes_partial, "_persist", lambda *args, **kwargs: events.append("totals"))

    assert not scheduled_grading._result_for_run(0, original.id)["ok"]
    assert events == ["grading", "capture failed"]
    monkeypatch.setattr(routes_course, "_gradebook_work",
                        lambda job, owner, course_id, selected, **kwargs: events.append("capture") or
                        {"ok": True, "matched_activity_ids": selected})

    def operation(sess, course, partial_id, date, **kwargs):
        return {"sega_date": date.strftime("%d/%m/%Y"), "computed": {"78900": 8.5}}

    def save(operation, *, identity, actor, replacement_baseline, before_save):
        before_save()
        events.append((operation["sega_date"], replacement_baseline))
        return {"ok": True, "outcome": "saved"}

    monkeypatch.setattr(sega_writer, "scheduled_operation", operation)
    monkeypatch.setattr(sega_writer, "save_scheduled", save)
    events.clear()
    result = scheduled_grading._result_for_run(0, original.id)
    assert result["ok"] and events == ["grading", "capture", "totals", ("05/10/2096", None)]
    assert scheduled_grading._upload(extension, course, professor)["date"] == "05/10/2096"
    assert events[-1] == ("05/10/2096", {"78900": 8.5})


def test_a_scheduled_grading_run_is_claimed_once_at_its_due_time(my_course, sign_in, monkeypatch):
    _, professor, course, activity = _course(my_course, sign_in)
    now = datetime.utcnow()
    with Session(engine, expire_on_commit=False) as sess:
        store.save_settings(sess, course.id, date_editor={"scheduled_grading": True})
        run = ScheduledGradingRun(course_id=course.id, partial_id=activity.partial_id, professor_id=professor.id,
                                  phase="original", due_at=now + timedelta(minutes=5), original_deadline=now,
                                  scope={"activities": [[activity.id, "11", "assign", "draft"]]})
        sess.add(run)
        sess.commit()
    launched = []
    monkeypatch.setattr(scheduled_grading.jobs, "launch",
                        lambda job_id, kind, **kwargs: launched.append(kwargs["params"]))
    scheduled_grading._launch(run.id)
    assert not launched
    with Session(engine) as sess:
        record = sess.get(ScheduledGradingRun, run.id)
        record.due_at = now - timedelta(seconds=1)
        sess.commit()
    scheduled_grading.tick()
    scheduled_grading.tick()
    assert len(launched) == 1 and launched[0]["activities"] == [activity.id]


def test_automatic_extension_waits_for_grade_capture_before_writing(my_course, sign_in, monkeypatch):
    _, _, course, activity = _course(my_course, sign_in)
    from musai.automation import credentials
    from musai.coursedates import apply
    from musai.grading import activity_grader

    now = datetime.utcnow().replace(second=0, microsecond=0)
    due, close = now - timedelta(hours=1), now + timedelta(hours=5)
    submitted = (due - timedelta(minutes=30)).isoformat() + "Z"
    rule = {"period": activity.partial_id, "due": late_windows._local(due).isoformat(),
            "close": late_windows._local(close).isoformat(), "base": 80, "cmid": "11",
            "section": 8, "tab": "Different week"}
    with Session(engine) as sess:
        late_windows.arm(sess, course, 1, {activity.id: rule}, {"11"})
        sess.commit()
    rows = [{"status": "submitted", "submitted_at": submitted, "email": "a90991@uach.mx", "current_grade": "0"}]
    monkeypatch.setattr(credentials, "resolve_for_professor", lambda *args, **kwargs: object())
    monkeypatch.setattr(activity_grader, "read_assignment", lambda **kwargs: {"participants": 1, "rows": rows})
    writes = []

    def writer(*, plan, **kwargs):
        writes.append(plan)
        return {"ok": True}

    monkeypatch.setattr(apply, "apply_plan", writer)
    late_windows.tick()
    assert not writes
    with Session(engine) as sess:
        window = sess.get(LateActivityWindow, activity.id)
        assert window.state == "waiting"
        window.check_at = now
        student = Student(matricula="90991", full_name="Synthetic student")
        sess.add(student)
        sess.flush()
        sess.add(Grade(student_id=student.id, activity_id=activity.id, value=0, source="moodle_csv"))
        sess.commit()
    late_windows.tick()
    assert len(writes) == 1
    change = writes[0].writable[0].changes[0]
    assert change.field == "cutoffdate" and change.when == late_windows._local(close)
    with Session(engine) as sess:
        assert sess.get(LateActivityWindow, activity.id).state == "open"


def test_a_run_cut_off_by_a_restart_goes_to_review_and_is_never_retried(my_course, sign_in, monkeypatch):
    """Task 09: a restart mid-run must not leave the run "running" forever, and must not re-run a
    grading pass or SEGA save that may already have happened."""
    _, professor, course, activity = _course(my_course, sign_in)
    now = datetime.utcnow()
    with Session(engine, expire_on_commit=False) as sess:
        store.save_settings(sess, course.id, date_editor={"scheduled_grading": True})
        job = JobRequest(kind=scheduled_grading.QUEUE_KIND, requested_by=professor.email, status="running",
                         params_json="{}", result_json=json.dumps({"last_progress_at": "2000-01-01T00:00:00Z"}))
        sess.add(job)
        sess.flush()
        run = ScheduledGradingRun(course_id=course.id, partial_id=activity.partial_id, professor_id=professor.id,
                                  phase="original", due_at=now - timedelta(hours=1), original_deadline=now,
                                  scope={"activities": [[activity.id, "11", "assign", "draft"]]},
                                  state="running", job_id=job.id)
        sess.add(run)
        sess.commit()
    launched = []
    monkeypatch.setattr(scheduled_grading.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    scheduled_grading.tick()
    scheduled_grading.tick()
    with Session(engine) as sess:
        assert sess.get(ScheduledGradingRun, run.id).state == "needs_review"
        settled = sess.get(JobRequest, job.id)
        assert settled.status == "failed" and json.loads(settled.result_json)["interrupted"] is True
    assert not launched


def test_a_live_job_in_this_process_is_not_called_interrupted():
    from musai import jobs

    old = {"id": 999_001, "status": "running", "created_at": datetime(2000, 1, 1),
           "result": {"last_progress_at": "2000-01-01T00:00:00Z"}}
    assert jobs.interrupted(old)
    with jobs._alive_lock:
        jobs._alive.add(999_001)
    try:
        assert not jobs.interrupted(old)
    finally:
        with jobs._alive_lock:
            jobs._alive.discard(999_001)
    assert not jobs.interrupted({**old, "status": "done"})


def test_a_course_on_a_direct_moodle_host_is_written_without_the_portal(my_course, sign_in, monkeypatch):
    """Task 09 (December 13, 2026): the Campus Virtual portal timed out while the Moodle host was
    fine. A course that lives on a known host is written through that host directly."""
    from musai.automation import credentials
    from musai.coursedates import apply
    from musai.coursedates.plan import PLANNED, ActivityPlan, CoursePlan, FieldChange
    from musai.moodle_spaces import PORTAL, course_host

    _, professor, course, _ = _course(my_course, sign_in)
    plan = CoursePlan(idc="117", activities=[ActivityPlan(
        cmid="11", modname="assign", name="Short essay", section=1, tab_label="", status=PLANNED,
        changes=[FieldChange("duedate", True, datetime(2096, 9, 1, 10, 0))])])
    calls = []
    monkeypatch.setattr(credentials, "resolve_for_professor", lambda *args, **kwargs: object())
    monkeypatch.setattr(routes_dates.jobs, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(apply, "apply_plan", lambda **kwargs: calls.append(kwargs) or {"ok": True, "failures": []})
    host = course_host(course)
    assert host and host != PORTAL
    assert routes_dates._apply_editor(1, professor.id, course.id, ("117", host), plan, {})["ok"]
    assert calls[0]["direct_host"] == host and calls[0]["expected_host"] == host
    calls.clear()
    with Session(engine) as sess:
        sess.get(Course, course.id).moodle_server = PORTAL
        sess.commit()
    routes_dates._apply_editor(1, professor.id, course.id, ("117", PORTAL), plan, {})
    assert calls[0]["direct_host"] == ""


def test_with_scheduled_work_off_late_extensions_and_grading_runs_are_unavailable(my_course, sign_in):
    """December 13, 2026: the pilot ships with no scheduled trigger, so nothing can be scheduled."""
    client, professor, course, _ = _course(my_course, sign_in)
    form = {"csrf": routes_dates._date_csrf(professor.id, course.id), "starts": "2096-09-01", "ends": "2096-12-14",
            "term": "semester", "exam_days": "7", "late_enabled": "yes", "late_duration": "2", "late_unit": "day",
            "scheduled_grading": "yes", "auto_sega": "yes", "action": "preview"}
    page = client.post(f"/courses/{course.id}/cronograma/editor", data=form).text
    assert "Currently unavailable" in page
    assert re.search(r'name="scheduled_grading" value="yes" data-late-toggle\s+disabled', page)
    with Session(engine) as sess:
        definitions, _ = editor.definitions(sess, course)
        stripped = routes_dates._within_scheduled_work(sess, editor.parse(form, definitions))
    assert not stripped.late.enabled and not stripped.scheduled_grading and not stripped.auto_sega
    assert all(window.late is None or not window.late.enabled for window in stripped.windows.values())


def _late(base="80", enabled="yes"):
    return {"starts": "2096-09-01", "ends": "2096-12-14", "term": "semester", "exam_days": "7",
            **({"late_enabled": "yes", "late_duration": "2", "late_unit": "day", "late_base": base} if enabled else {})}


def test_a_late_work_change_reaches_the_window_when_moodle_already_has_the_dates(my_course, sign_in, monkeypatch):
    """The window grades late work: "at 50%" or "no late work" must reach it with no Moodle date to change."""
    from musai.coursedates import current as moodle_dates

    monkeypatch.setattr(routes_dates.scheduled_work, "enabled", lambda sess=None: True)
    _client, _professor, course, assignment = _course(my_course, sign_in)

    def held(when):
        return {"enabled": True, "day": when.day, "month": when.month, "year": when.year, "hour": when.hour,
                "minute": when.minute, "opts": {}}

    with Session(engine, expire_on_commit=False) as sess:
        definitions, keys = editor.definitions(sess, course)

        def preview(form):
            return editor.preview(sess, course, editor.parse(form, definitions), keys)

        def arm(plan, late):
            late_windows.arm(sess, course, 1, late, {item.cmid for item in plan.writable})
            sess.commit()
            return sess.get(LateActivityWindow, assignment.id)

        plan, late, _ = preview(_late())
        assert arm(plan, late).base == 80
        fields = {item.cmid: {"fields": {change.field: held(change.when) for change in item.changes if change.when}}
                  for item in plan.writable}
        monkeypatch.setattr(moodle_dates, "stored", lambda *args: {"activities": fields})
        same, _, _ = preview(_late())
        assert "11" not in {item.cmid for item in same.writable}  # nothing to change anywhere
        plan, late, _ = preview(_late(base="50"))
        assert "11" in {item.cmid for item in plan.writable} and arm(plan, late).base == 50
        plan, late, _ = preview(_late(enabled=""))
        assert "11" in {item.cmid for item in plan.writable} and not late
        assert arm(plan, late).state == "cancelled"


def test_late_work_already_open_cannot_change_until_it_closes(my_course, sign_in, monkeypatch):
    monkeypatch.setattr(routes_dates.scheduled_work, "enabled", lambda sess=None: True)
    client, professor, course, assignment = _course(my_course, sign_in)
    now = datetime.utcnow()
    with Session(engine, expire_on_commit=False) as sess:
        definitions, keys = editor.definitions(sess, course)
        at_80, at_50 = (editor.parse(_late(base=base), definitions) for base in ("80", "50"))
        assert not editor.late_already_open(sess, course, at_80, at_50, keys)
        sess.add(LateActivityWindow(activity_id=assignment.id, course_id=course.id, professor_id=professor.id, job_id=1,
                                    scope={}, due_at=now - timedelta(days=1), closes_at=now + timedelta(days=1),
                                    base=80, state="open", opened_at=now, check_at=now))
        store.save_settings(sess, course.id, date_editor=at_80.model_dump(mode="json"))
        sess.commit()
        assert editor.late_already_open(sess, course, at_80, at_50, keys)
        assert not editor.late_already_open(sess, course, at_80, at_80, keys)
    page = client.post(f"/courses/{course.id}/cronograma/editor", data={
        **_late(base="50"), "csrf": routes_dates._date_csrf(professor.id, course.id), "action": "preview"})
    assert "Late work is already open" in page.text


def test_a_run_planned_before_forum_drafts_still_grades_its_own_activities(my_course, sign_in):
    _client, professor, course, assignment = _course(my_course, sign_in)
    with Session(engine, expire_on_commit=False) as sess:
        forum = Activity(course_id=course.id, partial_id=assignment.partial_id, name="Forum", category="general",
                         moodle_modname="forum", moodle_cmid=13)
        sess.add(forum)
        sess.flush()
        snap = store.snapshot(sess, course.id)
        for item in snap["sections"][0]["activities"]:
            item["grading_method"] = "assistant" if item["cmid"] == "11" else "moodle"
        snap["sections"][0]["activities"].append(
            {"cmid": "13", "modname": "forum", "name": "Forum", "grading_method": "assistant"})
        store.save_snapshot(sess, course.id, snap)
        partial = sess.get(Partial, assignment.partial_id)
        rows = [row for row in scheduled_grading.queue.rows(sess, course.id) if row["action"] in {"draft", "check"}]
        assert {row["activity"].moodle_modname for row in rows} >= {"assign", "forum"}
        before = sorted(scheduled_grading._binding(row) for row in rows if row["activity"].moodle_modname != "forum")
        scope = {"course": "117", "host": "virtual3.uach.mx", "semester": course.semester_id,
                 "evaluation": "PARCIAL 1", "activities": before}
        run = SimpleNamespace(professor_id=professor.id, scope=scope, phase="original")
        assert [row["activity"].id for row in scheduled_grading._targets(sess, course, partial, run)] == [r[0] for r in before]
        run.scope = {**scope, "forum_drafts": True}  # planned today, then a forum was added: review it
        try:
            scheduled_grading._targets(sess, course, partial, run)
        except ValueError as exc:
            assert "changed" in str(exc)
        else:
            raise AssertionError("a forum added after planning must send the run to review")
