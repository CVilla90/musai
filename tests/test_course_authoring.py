"""Course authoring for approved professors in their own courses (December 13, 2026).

Who may create and change content, and the hide / show / remove actions with their guards.
"""
import json
from types import SimpleNamespace

import pytest

from musai.config import settings
from musai.coursebuild import content_agent, content_moodle
from musai.web import routes_content


def _professor(pid=1, email="prof@uach.mx", access="approved"):
    return SimpleNamespace(id=pid, email=email, access=access)


def _course(env="prod", server="virtual3.uach.mx", owner=1):
    return SimpleNamespace(moodle_env=env, moodle_server=server, professor_id=owner)


@pytest.fixture
def review_on(monkeypatch):
    monkeypatch.setattr(settings, "access_review", True)
    monkeypatch.setattr(settings, "course_authoring", True)
    monkeypatch.setattr(settings, "admin_email", "owner@uach.mx")


@pytest.mark.parametrize("server", ["virtual3.uach.mx", "aulas1.uach.mx", "aulas2"])
def test_an_approved_professor_authors_in_their_own_course_on_a_moodle_host(review_on, server):
    assert routes_content.authoring_enabled(_professor(), _course(server=server))


@pytest.mark.parametrize("professor, course, why", [
    (_professor(access="pending"), _course(), "not approved yet"),
    (_professor(access="banned"), _course(), "banned"),
    (_professor(), _course(owner=2), "someone else's course"),
    (_professor(), _course(server="cvirtual.uach.mx"), "the Campus Virtual portal"),
    (_professor(), _course(server="example.com"), "not a UACH Moodle host"),
    (_professor(), _course(env="staging"), "Capacitación is the owner's local development space"),
])
def test_authoring_stays_closed(review_on, professor, course, why):
    assert not routes_content.authoring_enabled(professor, course), why


def test_the_switch_closes_authoring_in_production_courses(review_on, monkeypatch):
    monkeypatch.setattr(settings, "course_authoring", False)
    assert not routes_content.authoring_enabled(_professor(), _course())


SNAPSHOT = {
    "format": "onetopic", "formats": ["onetopic"], "introduction_authoring": True, "pilot": False,
    "sections": [
        {"id": "50", "name": "General", "number": 0, "visible": True, "modules": ["1"]},
        {"id": "51", "name": "Unit 1", "number": 1, "visible": True, "modules": ["2", "3"]},
        {"id": "52", "name": "Old drafts", "number": 2, "visible": False, "modules": []},
    ],
    "quizzes": [],
    "activities": [
        {"id": "1", "name": "Avisos", "module": "forum", "section": "50", "visible": True},
        {"id": "2", "name": "Reading", "module": "page", "section": "51", "visible": True},
        {"id": "3", "name": "Draft task", "module": "assign", "section": "51", "visible": False},
    ],
}


def _one(action, snapshot=SNAPSHOT):
    return content_agent.validated(json.dumps({"message": "Ready", "actions": [action]}), snapshot, hidden=True)


def test_hide_and_show_target_one_activity_or_tab():
    hide = _one({"kind": "hide", "target": "activity:2"}).actions[0]
    assert hide.affected == [{"id": "2", "name": "Reading", "module": "page", "type": "activity"}]
    show = _one({"kind": "show", "target": "section:52"}).actions[0]
    assert show.affected == [{"id": "52", "name": "Old drafts", "type": "section"}]
    assert _one({"kind": "show", "target": "Draft task"}).actions[0].affected[0]["id"] == "3"
    with pytest.raises(content_agent.ReviewError, match="already visible"):
        _one({"kind": "show", "target": "activity:2"})
    with pytest.raises(content_agent.ReviewError, match="already hidden"):
        _one({"kind": "hide", "target": "section:52"})
    with pytest.raises(content_agent.ReviewError, match="general section"):
        _one({"kind": "hide", "target": "section:50"})
    with pytest.raises(content_agent.ReviewError, match="identifiable"):
        _one({"kind": "hide", "target": "activity:999"})


def test_remove_takes_an_activity_or_an_empty_tab_and_needs_authoring():
    assert _one({"kind": "remove", "target": "activity:3"}).actions[0].affected[0]["module"] == "assign"
    assert _one({"kind": "remove", "target": "section:52"}).actions[0].affected[0]["type"] == "section"
    with pytest.raises(content_agent.ReviewError, match="empty tab"):
        _one({"kind": "remove", "target": "section:51"})
    with pytest.raises(content_agent.ReviewError, match="one action"):
        content_agent.validated(json.dumps({"message": "Ready", "actions": [
            {"kind": "remove", "target": "activity:3"}, {"kind": "hide", "target": "activity:2"},
        ]}), SNAPSHOT, hidden=True)
    with pytest.raises(content_agent.ReviewError, match="not available"):
        _one({"kind": "remove", "target": "activity:3"}, {**SNAPSHOT, "introduction_authoring": False})
    assert content_agent.TONES["remove"] == "remove" and "remove" in content_agent.REMOVALS
    assert content_agent.TONES["hide"] == content_agent.TONES["show"] == "change"


class FakeMoodle(content_moodle.ContentMoodle):
    def __init__(self, *, authoring=True, stuck=False):
        super().__init__(None, "https://virtual3.uach.mx", 9023, "key")
        self.authoring = authoring
        self.stuck = stuck
        self.calls = []
        self.sections = [{"id": 51, "number": 1, "title": "Unit 1", "visible": 1, "cmlist": ["2"]},
                         {"id": 52, "number": 2, "title": "Old drafts", "visible": 0, "cmlist": []}]
        self.cms = [{"id": 2, "name": "Reading", "module": "page", "sectionid": 51, "visible": 1}]

    def ajax(self, method, **args):
        self.calls.append((method, args))
        if self.stuck:
            return
        action, target = args["action"], args["ids"][0]
        if action == "cm_hide":
            next(cm for cm in self.cms if cm["id"] == target)["visible"] = 0
        elif action == "section_show":
            next(s for s in self.sections if s["id"] == target)["visible"] = 1
        elif action == "cm_delete":
            self.cms = [cm for cm in self.cms if cm["id"] != target]
        elif action == "section_delete":
            self.sections = [s for s in self.sections if s["id"] != target]

    def state(self):
        return {"section": [dict(s) for s in self.sections], "cm": [dict(cm) for cm in self.cms]}


def _action(kind, affected):
    return content_agent.Action(kind=kind, target=f"{affected['type']}:{affected['id']}", affected=[affected])


def test_visibility_changes_are_read_back_from_moodle():
    site = FakeMoodle()
    saved = site.set_visibility(_action("hide", {"id": "2", "name": "Reading", "module": "page", "type": "activity"}))
    assert saved == {"id": "2", "name": "Reading", "visible": False}
    assert site.calls == [("core_courseformat_update_course", {"action": "cm_hide", "ids": [2]})]
    assert site.set_visibility(_action("show", {"id": "52", "name": "Old drafts", "type": "section"}))["visible"]
    with pytest.raises(RuntimeError, match="verify"):
        FakeMoodle(stuck=True).set_visibility(
            _action("hide", {"id": "2", "name": "Reading", "module": "page", "type": "activity"}))


def test_removal_is_read_back_and_refuses_changed_or_non_empty_targets():
    site = FakeMoodle()
    assert site.remove(_action("remove", {"id": "2", "name": "Reading", "module": "page", "type": "activity"})) == {
        "name": "Reading", "removed_id": "2"}
    assert not site.cms
    with pytest.raises(RuntimeError, match="changed"):
        FakeMoodle().remove(_action("remove", {"id": "2", "name": "Renamed", "module": "page", "type": "activity"}))
    with pytest.raises(RuntimeError, match="empty tab"):
        FakeMoodle().remove(_action("remove", {"id": "51", "name": "Unit 1", "type": "section"}))
    assert FakeMoodle().remove(_action("remove", {"id": "52", "name": "Old drafts", "type": "section"}))["removed_id"] == "52"
    with pytest.raises(RuntimeError, match="verify"):
        FakeMoodle(stuck=True).remove(_action("remove", {"id": "2", "name": "Reading", "module": "page", "type": "activity"}))


def test_a_session_without_authoring_cannot_change_content():
    site = FakeMoodle(authoring=False)
    with pytest.raises(RuntimeError, match="not available"):
        site.set_visibility(_action("hide", {"id": "2", "name": "Reading", "module": "page", "type": "activity"}))
    with pytest.raises(RuntimeError, match="not available"):
        site.remove(_action("remove", {"id": "2", "name": "Reading", "module": "page", "type": "activity"}))
    assert not site.calls


def test_an_activity_with_student_grades_is_never_deleted(tmp_path, monkeypatch):
    from datetime import date

    from sqlmodel import Session, SQLModel, create_engine

    from musai.models import Activity, Course, Grade, Professor, Semester, Student

    engine = create_engine(f"sqlite:///{(tmp_path / 'grades.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(routes_content, "engine", engine)
    with Session(engine) as sess:
        prof = Professor(email="prof@uach.mx", name="Prof")
        semester = Semester(name="2026-2", starts_on=date(2026, 8, 1), ends_on=date(2026, 12, 31))
        sess.add_all([prof, semester])
        sess.commit()
        course = Course(professor_id=prof.id, semester_id=semester.id, moodle_course_id="9023", moodle_env="prod",
                        subject="English I", level=1, group_code="1-LED-A")
        sess.add(course)
        sess.commit()
        graded = Activity(course_id=course.id, moodle_cmid=2, name="Reading", category="default")
        empty = Activity(course_id=course.id, moodle_cmid=3, name="Draft task", category="default")
        student = Student(matricula="000000", full_name="Student")
        sess.add_all([graded, empty, student])
        sess.commit()
        sess.add(Grade(student_id=student.id, activity_id=graded.id, value=8.0))
        sess.commit()
        course_ref = SimpleNamespace(id=course.id)

    def proposal(cmid):
        return SimpleNamespace(actions=[_action("remove", {"id": cmid, "name": "x", "module": "page", "type": "activity"})])

    with pytest.raises(content_agent.ReviewError, match="student grades"):
        routes_content._refuse_graded_removal(course_ref, proposal("2"))
    routes_content._refuse_graded_removal(course_ref, proposal("3"))


def test_light_marks_render_as_safe_html_only():
    from musai.coursebuild.content_lesson import plain_paragraphs

    html = plain_paragraphs("## Before class\n\n- Read **page 4**\n- Bring <b>notes</b>\n\n1. Listen\n2. Repeat\n\nPlain line")
    assert html == ("<h3>Before class</h3><ul><li>Read <strong>page 4</strong></li>"
                    "<li>Bring &lt;b&gt;notes&lt;/b&gt;</li></ul><ol><li>Listen</li><li>Repeat</li></ol><p>Plain line</p>")
    assert plain_paragraphs("- one\nnot a bullet") == "<p>- one<br>not a bullet</p>"


@pytest.mark.parametrize("layout, needle", [
    ("banner", "border-radius:.75rem"), ("callout", "border-left:6px solid #B42318"), ("card", "border-left:4px solid #B42318"),
])
def test_description_layouts_use_inline_styles(layout, needle):
    from musai.coursebuild.content_lesson import render_description

    action = content_agent.Action.model_validate({
        "kind": "choice", "name": "Week <1>", "section": "section:51", "description": "Pick **one** idea.",
        "options": ["Ready", "One more example"],
        "description_layout": layout, "description_style": {"background": "#FFFFFF", "accent": "#B42318"},
    })
    html = render_description(action)
    assert needle in html and "<style" not in html and "class=" not in html
    assert "<script" not in html and ("Week &lt;1&gt;" in html if layout == "banner" else "Week" not in html)


def test_quiz_restores_need_authoring():
    with pytest.raises(content_agent.ReviewError, match="not available in this course"):
        _one({"kind": "restore_activity", "name": "Coffee"}, {**SNAPSHOT, "restore_available": False})


def test_a_job_cut_off_by_a_restart_does_not_block_new_requests(monkeypatch):
    from datetime import datetime, timedelta

    from musai import jobs

    old = {"id": 1, "status": "running", "running": True, "stale": False, "params": {"target": "5"},
           "created_at": datetime.utcnow() - timedelta(minutes=2), "result": {}}
    monkeypatch.setattr(jobs, "recent", lambda **_: [old])
    monkeypatch.setattr(jobs, "_PROCESS_STARTED", datetime.utcnow())  # this process started after it
    assert jobs.running_for("prof@uach.mx", "content_assistant", target="5") is None
    monkeypatch.setattr(jobs, "_PROCESS_STARTED", datetime.utcnow() - timedelta(hours=1))
    assert jobs.running_for("prof@uach.mx", "content_assistant", target="5") is old


def test_a_forum_without_a_rubric_is_an_ungraded_discussion():
    from musai.coursebuild.content_lesson import resource_fields

    forum = content_agent.Action.model_validate({
        "kind": "forum", "name": "Preséntate", "section": "section:51", "description": "Say hello."})
    controls = {"cutoffdate[enabled]": None, "grade_forum_notify": None}
    fields = resource_fields({"controls": controls}, forum, "<p>Say hello.</p>")
    assert fields["grade_forum[modgrade_type]"] == "none" and "grade_forum[modgrade_point]" not in fields
    assert fields["duedate[enabled]"] == "0"
    graded = content_agent.Action.model_validate({
        "kind": "forum", "name": "Debate", "section": "section:51", "description": "Argue.",
        "closes": "2027-02-08T20:00", "criteria": [{"criterion": "Post", "points": 60}, {"criterion": "Reply", "points": 40}]})
    assert graded.criteria and graded.closes
    with pytest.raises(ValueError):
        content_agent.Action.model_validate({
            "kind": "forum", "name": "Debate", "section": "section:51", "description": "Argue.",
            "criteria": [{"criterion": "Post", "points": 30}]})


def test_a_quiz_settings_change_that_repeats_the_quiz_name_is_not_a_rename():
    # Live run, December 13, 2026: Gemini wrote the quiz's own name in `name`, which sent a
    # time-limit change down the pilot-only rename path and refused it in a real course.
    snapshot = {"format": "tiles", "sections": [{"id": "77", "name": "Week 1", "number": 1}],
                "quizzes": [{"id": "900", "section": "77", "name": "Saludos en inglés"}]}
    proposal = content_agent.validated(json.dumps({"message": "", "actions": [{
        "kind": "edit_quiz", "name": "Saludos en inglés", "target": "quiz:900", "limit_minutes": 10, "attempts": 2,
    }]}), snapshot, hidden=True)
    action = proposal.actions[0]
    assert action.name is None and action.settings_only()
    assert action.affected == [{"id": "900", "name": "Saludos en inglés"}]
