"""Deleting several things, or the whole course, from the chat: one list, one typed confirmation, a backup first, and
tabs only after Moodle finished deleting their activities (December 23, 2026)."""
import html
import json
import re
from contextlib import contextmanager

import pytest
from sqlmodel import Session, select

from musai import transfer
from musai.ai import gemini
from musai.config import settings
from musai.coursebuild import content_agent, content_history, content_moodle
from musai.models import Activity, ActivityUnassigned, AuditLog, Grade, GradebookItem, Partial, Student
from musai.web import routes_content
from tests.test_content_assistant import authoring_snapshot, pilot, wait  # noqa: F401  (fixture)

ACTIVITIES = [("30", "Avisos", "forum", "9000"), ("29", "Welcome", "label", "9000"), ("31", "Tarea 1", "assign", "9001"),
              ("32", "Tarea 2", "assign", "9002"), ("33", "Quiz 1", "quiz", "9002")]


def _course():
    snapshot = authoring_snapshot()
    snapshot["activities"] = [{"id": i, "name": n, "module": m, "section": s, "visible": True} for i, n, m, s in ACTIVITIES]
    snapshot["sections"] = [{"id": i, "name": n, "number": k, "visible": True,
                             "modules": [a[0] for a in ACTIVITIES if a[3] == i]}
                            for k, (i, n) in enumerate((("9000", "General"), ("9001", "Week 1"), ("9002", "Week 2"),
                                                        ("9003", "Week 3")))]
    snapshot["quizzes"] = [{"id": "33", "name": "Quiz 1", "section": "9002"}]
    snapshot["backup_activities"] = []
    return snapshot


def _plan(*actions, snapshot=None):
    text = json.dumps({"message": "Ready", "actions": list(actions)})
    return content_agent.validated(text, snapshot or _course(), hidden=True).actions[0]


def _ids(entries):
    return [entry["id"] for entry in entries]


def test_the_whole_course_is_every_tab_and_activity_but_announcements_and_the_general_section():
    action = _plan({"kind": "remove_many", "targets": ["course"]})
    assert _ids(action.affected) == ["29", "31", "32", "33", "9001", "9002", "9003"]
    assert [(entry["id"], entry["why"]) for entry in action.kept] == [("30", "announcements"), ("9000", "general")]


@pytest.mark.parametrize("actions, going", [
    # A tab with activities goes with all of them, whichever way Gemini says it.
    ([{"kind": "remove", "target": "section:9002"}], ["32", "33", "9002"]),
    ([{"kind": "remove_many", "target": "section:9002", "name": "Week 2", "section": "Week 2"}], ["32", "33", "9002"]),
    ([{"kind": "remove", "targets": ["activity:31", "quiz:33"]}], ["31", "33"]),
    # Several deletions become one plan, past the limit of eight actions too.
    ([{"kind": "remove", "target": "activity:31"}, {"kind": "remove_quiz", "target": "quiz:33"},
      {"kind": "remove", "target": "section:9003"}], ["31", "33", "9003"]),
    ([{"kind": "remove", "target": f"activity:{i}"} for i in (29, 31, 32, 33, 29, 31, 32, 33, 33)], ["29", "31", "32", "33"]),
    # Announcements stay even when the plan names them.
    ([{"kind": "remove_many", "targets": ["activity:30", "activity:31", "activity:32"]}], ["31", "32"]),
])
def test_one_plan_holds_every_deletion(actions, going):
    action = _plan(*actions)
    assert action.kind == "remove_many" and _ids(action.affected) == going


def test_one_thing_keeps_its_own_card():
    assert _plan({"kind": "remove", "target": "activity:30"}).affected[0]["name"] == "Avisos"
    assert _plan({"kind": "remove_many", "targets": ["section:9003"]}).kind == "remove"
    alone = _plan({"kind": "remove_many", "targets": ["activity:31"]})
    assert (alone.kind, alone.target, alone.section) == ("remove", "activity:31", "Week 1")


@pytest.mark.parametrize("targets, why", [(["activity:999"], "isn't in this course"), (["section:9000"], None),
                                          (["Nothing"], "isn't in this course")])
def test_what_cannot_be_deleted_is_refused(targets, why):
    if why is None:  # the general section: its content goes (one label here), never the section itself
        assert _plan({"kind": "remove_many", "targets": targets}).target == "activity:29"
        return
    with pytest.raises(content_agent.ReviewError, match=why):
        _plan({"kind": "remove_many", "targets": targets})
    with pytest.raises(content_agent.InvalidProposal):
        _plan({"kind": "remove_many", "targets": []})


def test_an_empty_course_and_subsections():
    empty = {**_course(), "activities": [], "sections": _course()["sections"][:1]}
    with pytest.raises(content_agent.ReviewError, match="nothing there"):
        _plan({"kind": "remove_many", "targets": ["course"]}, snapshot=empty)
    nested = _course()
    nested["activities"][2]["module"] = "subsection"
    with pytest.raises(content_agent.ReviewError, match="subsections"):
        _plan({"kind": "remove_many", "targets": ["course"]}, snapshot=nested)
    with pytest.raises(content_agent.ReviewError, match="Editing isn't turned on"):
        _plan({"kind": "remove_many", "targets": ["course"]}, snapshot={**_course(), "introduction_authoring": False})


def test_a_bulk_deletion_is_never_approved_on_its_own_and_reads_well_in_the_memory():
    text = json.dumps({"message": "Ready", "actions": [{"kind": "remove_many", "targets": ["course"]}]})
    proposal = content_agent.validated(text, _course(), hidden=True)
    assert not content_agent.eligible_for_auto_approval(proposal, hidden=True)
    assert content_agent.TONES["remove_many"] == "remove"
    said = content_history.outcome({"result": {"proposal": proposal.model_dump(mode="json")}})
    assert "remove_many Welcome, Tarea 1" in said


# ── Moodle ──────────────────────────────────────────────────────────────────────────────────────────────────────────

class FakeMoodle(content_moodle.ContentMoodle):
    """A Moodle whose recycle bin receives the deleted activities `slow` reads later."""

    def __init__(self, *, slow=0, bin_shown=True, page_breaks=False, stop_after=None):
        super().__init__(None, "https://capacitacion.uach.mx", 162, "key")
        self.authoring = True
        self.course, self.calls, self.deleted = _course(), [], 0
        self.slow, self.bin_shown, self.broken, self.stop_after = slow, bin_shown, page_breaks, stop_after

    def state(self):
        return {"section": [{"id": int(s["id"]), "number": s["number"], "title": s["name"],
                             "cmlist": [a["id"] for a in self.course["activities"] if a["section"] == s["id"]]}
                            for s in self.course["sections"]],
                "cm": [{"id": int(a["id"]), "name": a["name"], "module": a["module"], "sectionid": a["section"]}
                       for a in self.course["activities"]]}

    def ajax(self, method, **args):
        self.calls.append((args["action"], args["ids"]))
        ids = {str(i) for i in args["ids"]}
        if args["action"] == "cm_delete":
            if self.stop_after is not None:
                ids = set(sorted(ids)[:self.stop_after])
            self.course["activities"] = [a for a in self.course["activities"] if a["id"] not in ids]
            self.deleted += len(ids)
            if self.stop_after is not None:
                raise content_moodle.MoodleSourceError("Moodle could not verify the current course state.")
        else:
            assert self.slow <= 0, "a tab was deleted while Moodle was still deleting its activities"
            self.course["sections"] = [s for s in self.course["sections"] if s["id"] not in ids]

    def _recycled(self):
        if not self.bin_shown:
            return None
        if self.deleted and self.slow > 0:
            self.slow -= 1
            return 13
        return 13 + self.deleted

    def _course_page_opens(self):
        return not self.broken

    def course_form(self):
        return {"controls": {"automaticenddate": None}}

    def submit(self, path, form, changes, button, **kwargs):
        self.calls.append((button, changes))
        self.broken = False


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(content_moodle, "sleep", lambda _: None)


def _remove(site, targets=("course",)):
    action, steps, removed = _plan({"kind": "remove_many", "targets": list(targets)}), [], []
    return site.remove_many(action, progress=steps.append, on_removed=removed.extend), steps, removed


def test_tabs_wait_until_moodle_finished_deleting_their_activities(no_wait, monkeypatch):
    monkeypatch.setattr(content_moodle, "REMOVE_BATCH", 3)
    site = FakeMoodle(slow=4)
    saved, steps, removed = _remove(site)
    assert saved == {"activities": 4, "tabs": 3, "text": False, "tabs_left": [], "page": "ok"}
    assert site.calls == [("cm_delete", [29, 31, 32]), ("cm_delete", [33]), ("section_delete", [9001]),
                          ("section_delete", [9002]), ("section_delete", [9003])]
    assert _ids(site.course["activities"]) == ["30"] and _ids(site.course["sections"]) == ["9000"]
    assert _ids(removed) == ["29", "31", "32", "33", "9001", "9002", "9003"]
    assert "Waiting for Moodle to finish deleting the activities…" in steps


@pytest.mark.parametrize("site", [{"slow": 10_000}, {"bin_shown": False}])
def test_tabs_stay_when_moodle_does_not_say_it_finished(no_wait, monkeypatch, site):
    monkeypatch.setattr(content_moodle, "monotonic", iter(range(0, 10_000_000, 100)).__next__)
    moodle = FakeMoodle(**site)
    saved, _, _ = _remove(moodle)
    assert saved["tabs"] == 0 and saved["tabs_left"] == ["Week 1", "Week 2", "Week 3"]
    assert not any(call[0] == "section_delete" for call in moodle.calls)


def test_a_broken_course_page_is_repaired_by_saving_the_course_unchanged(no_wait):
    site = FakeMoodle(page_breaks=True)
    assert _remove(site)[0]["page"] == "repaired"
    assert site.calls[-1] == ("saveanddisplay", {"automaticenddate": "0"})


def test_a_deletion_that_stops_midway_says_what_is_gone(no_wait):
    site, removed = FakeMoodle(stop_after=2), []
    with pytest.raises(content_moodle.MoodleSourceError):
        site.remove_many(_plan({"kind": "remove_many", "targets": ["course"]}), progress=lambda _: None,
                         on_removed=removed.extend)
    assert _ids(removed) == ["29", "31"] and _ids(site.course["sections"]) == ["9000", "9001", "9002", "9003"]


def test_nothing_is_deleted_when_the_course_changed(no_wait):
    site = FakeMoodle()
    site.course["activities"][3]["name"] = "Renamed"
    with pytest.raises(content_moodle.MoodleSourceError, match="changed"):
        _remove(site)
    assert not site.calls


# ── The chat ────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def chat(pilot, monkeypatch, no_wait):  # noqa: F811
    client, engine, (professor_id, course_id, _), _, _ = pilot
    site, backups = FakeMoodle(), []
    site.snapshot = lambda: json.loads(json.dumps(site.course))
    monkeypatch.setattr(transfer, "run_backup", lambda professor, course, **_: backups.append(course.id) or
                        {"ok": True, "file": f"C:/backups/{course.group_code}.mbz"})

    @contextmanager
    def connect(*_, **__):
        yield site

    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.gemini, "generate", lambda **_: gemini.AiResult(ok=True, text=json.dumps(
        {"message": "Here is everything.", "actions": [{"kind": "remove_many", "targets": ["course"]}]})))
    csrf = routes_content._csrf(professor_id, course_id)
    base = f"/courses/{course_id}/content-assistant"

    def ask(status="done"):
        client.post(base + "/propose", data={"csrf": csrf, "hidden": True, "auto_approve": True,
                                             "prompt": "Borra todas las pestañas y su contenido"})
        return wait(settings.owner_email, status=status)

    def review(job, status="done", **data):
        reply = client.post(f"{base}/{job['id']}/review", data={"csrf": csrf, **data})
        return reply, wait(settings.owner_email, status=status)

    def card(job):
        page = client.get(f"{base}/{job['id']}").text
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page[page.find('id="content-proposal"'):])).split())

    return ask, review, card, site, backups, engine, course_id


def test_the_whole_course_goes_after_the_typed_phrase_with_a_backup_first(chat):
    ask, review, card, site, backups, engine, _ = chat
    job = ask()
    shown = card(job)
    assert "Tabs 3" in shown and "Activities 4" in shown and "Type DELETE FCCF_Eng_I to delete." in shown
    assert "Tarea 2" in shown and "Avisos · The course's Announcements forum" in shown
    for wrong in ({"decision": "confirm_remove"}, {"decision": "approve"}, {"decision": "approve", "phrase": "DELETE"}):
        reply, _ = review(job, **wrong)
        assert reply.status_code == 422 and "DELETE FCCF_Eng_I" in reply.json()["detail"]
    assert not site.calls and not backups
    _, job = review(job, decision="confirm_remove", phrase=" borrar  fccf_eng_i ", safety="yes")
    assert job["result"]["ok"], job["result"]
    assert len(backups) == 1 and _ids(site.course["sections"]) == ["9000"]
    done = card(job)
    assert "Changes verified in Moodle" in done and "Tabs 3 · Activities 4" in done and "Download the safety backup" in done
    with Session(engine) as sess:
        rows = [(row.action, json.loads(row.detail_json)) for row in sess.exec(select(AuditLog))]
    assert _ids([entry for action, detail in rows if action == "content_removed" for entry in detail["removed"]]) == [
        "29", "31", "32", "33", "9001", "9002", "9003"]
    assert next(d["verified"] for a, d in rows if a == "content_apply_verified")["tabs"] == 3


def _record(sess, course_id, cmid, **more):
    row = Activity(course_id=course_id, name=f"Activity {cmid}", category="general", moodle_modname="assign",
                   moodle_cmid=cmid)
    sess.add(row)
    sess.flush()
    for model, fields in more.items():
        sess.add({"item": GradebookItem, "late": ActivityUnassigned, "grade": Grade}[model](activity_id=row.id, **fields))
    return row.id


def test_musai_forgets_what_it_deleted_unless_a_student_has_a_grade(chat, pilot):  # noqa: F811
    ask, review, _, _, _, engine, course_id = chat
    other = pilot[2][2]
    with Session(engine) as sess:
        student = Student(matricula="999001", full_name="Synthetic Student")
        sess.add(student)
        sess.flush()
        plain = _record(sess, course_id, 31, item={"weight_pct": 10}, late={})
        zero = _record(sess, course_id, 32, grade={"student_id": student.id, "value": 0})
        news, elsewhere = _record(sess, course_id, 30), _record(sess, other, 33)
        sess.commit()
    _, job = review(ask(), decision="confirm_remove", phrase="DELETE FCCF_Eng_I")
    assert job["result"]["ok"]
    with Session(engine) as sess:
        assert {row.id for row in sess.exec(select(Activity))} == {zero, news, elsewhere}
        assert not sess.get(GradebookItem, plain) and not sess.get(ActivityUnassigned, plain)


def test_a_failed_backup_deletes_nothing_and_unticking_it_skips_it(chat, monkeypatch):
    ask, review, _, site, backups, *_ = chat
    monkeypatch.setattr(transfer, "run_backup", lambda *_, **__: {"ok": False, "error": "no space"})
    _, job = review(ask(), "failed", decision="confirm_remove", phrase="DELETE FCCF_Eng_I", safety="yes")
    assert "nothing was deleted" in job["result"]["error"] and not site.calls
    _, job = review(ask(), decision="confirm_remove", phrase="DELETE FCCF_Eng_I")
    assert job["result"]["ok"] and not backups and "safety_backup" not in job["result"]


def test_a_stopped_deletion_shows_what_went(chat):
    ask, review, card, site, *_ = chat
    site.stop_after = 2
    _, job = review(ask(), "failed", decision="confirm_remove", phrase="DELETE FCCF_Eng_I")
    assert "Deleted before it stopped: Tabs 0 · Activities 2" in card(job)


def test_activities_with_student_grades_stay_with_their_tab(chat):
    ask, review, card, site, _, engine, course_id = chat
    with Session(engine) as sess:
        period = Partial(course_id=course_id, name="Parcial 1", sega_evaluacion="PARCIAL 1")
        student = Student(matricula="999001", full_name="Synthetic Student")
        sess.add_all([period, student])
        sess.flush()
        quiz = Activity(course_id=course_id, partial_id=period.id, name="Quiz 1", category="exam", moodle_modname="quiz",
                        moodle_cmid=33)
        sess.add(quiz)
        sess.flush()
        sess.add(Grade(student_id=student.id, activity_id=quiz.id, value=88))
        sess.commit()
    job = ask()
    assert "Quiz 1 · Has student grades in MUS+AI" in card(job) and "Week 2 · Has student grades in MUS+AI" in card(job)
    review(job, decision="confirm_remove", phrase="DELETE FCCF_Eng_I")
    assert _ids(site.course["activities"]) == ["30", "33"] and _ids(site.course["sections"]) == ["9000", "9002"]
