"""Missing work counted as 0 in Moodle too, for one grading period (December 25, 2026).

Two halves: Moodle's own switch, against a small gradebook that answers with its real pages' shapes, and the chat: the card,
nothing changed before Approve, and the way back.
"""
from contextlib import contextmanager
import json
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import sync_playwright
import pytest
from sqlmodel import Session, select

from musai.ai import gemini
from musai.assistant import course_history, course_missing as chat, course_reader
from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.moodle_direct import MoodleSourceError
from musai.coursebuild import content_moodle
from musai.db import engine
from musai.grading import empty_in_moodle as switch
from musai.models import Activity, AuditLog, Course, Partial, Professor
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)
from tests.test_student_dates import OWNER, parse  # noqa: F401  (fixture)


class Gradebook:
    """`/grade/edit/tree`: the course (1), Partial 1 (2) with Homework (3) and Exam (4) inside, Partial 2 (5)."""
    origin = "https://moodle.test"

    def __init__(self, parse):  # noqa: F811
        self.names = {"1": ("", "English"), "2": ("1", "Partial 1"), "3": ("2", "Homework"), "4": ("2", "Exam"), "5": ("1", "Partial 2")}
        self.items = [("3", "Project", "501"), ("3", "Practice A", "503"), ("3", "Practice B", "504"), ("3", "Participation", ""), ("4", "Exam", "502"),
                      ("5", "Later quiz", "601"), ("1", "Make-up exam", "602")]
        self.excluded = {key: True for key in self.names}
        self.posts, self.keep, self.locked = [], True, False
        self.request, self.evaluate = SimpleNamespace(fetch=self.fetch), parse

    def fetch(self, url, *, method="GET", data=None, **_):
        path, query = urlsplit(url).path, dict(parse_qsl(urlsplit(url).query))
        if method == "POST":
            sent = dict(parse_qsl(data, keep_blank_values=True))
            assert path == switch.FORM and sent["submitbutton"] == "Save" and "cancel" not in sent and sent["fullname"] == self.names[sent["id"]][1]
            self.posts.append(sent)
            if self.keep:
                self.excluded[sent["id"]] = sent.get(switch.SWITCH) == "1"
            return SimpleNamespace(status=303, ok=False, url=url, headers={}, text=lambda: "")
        html = self.tree() if path == switch.TREE else self.form(query["id"])
        return SimpleNamespace(status=200, ok=True, url=url, headers={}, text=lambda: html)

    def tree(self):
        rows = "".join(f"<tr class='category' data-category='cg{key}'" + (f" data-parent-category='cg{parent}'" if parent else "")
                       + f"><td><div class='rowtitle'>{name}</div></td></tr>" for key, (parent, name) in self.names.items())
        return "<table>" + rows + "".join(
            f"<tr class='item' data-itemid='9{n}' data-parent-category='cg{category}'><td><div class='rowtitle'>"
            + (f"<a class='gradeitemheader' href='{self.origin}/mod/quiz/view.php?id={cmid}'>{name}</a>" if cmid else name) + "</div></td></tr>"
            for n, (category, name, cmid) in enumerate(self.items)) + "</table>"

    def form(self, key):
        box = "" if self.locked else f"<input type='checkbox' name='{switch.SWITCH}' value='1'{' checked' if self.excluded[key] else ''}>"
        return (f"<form method='post' action='{self.origin}{switch.FORM}'><input type='hidden' name='sesskey' value='k'><input type='hidden' name='id' value='{key}'>"
                f"<input type='hidden' name='courseid' value='581'><input name='fullname' value='{self.names[key][1]}'>{box}"
                "<select name='aggregation'><option value='10'>Mean</option><option value='13' selected>Natural</option></select>"
                "<input type='submit' name='submitbutton' value='Save'><input type='submit' name='cancel' value='Cancel'></form>")


@pytest.fixture
def moodle(parse):  # noqa: F811
    fake = Gradebook(parse)
    return fake, content_moodle.ContentMoodle(fake, fake.origin, 581, "k")


P1 = {"501", "502", "503", "504"}


def test_only_the_categories_of_that_period_alone_are_touched(moodle):
    fake, site = moodle

    def names(mine=P1):
        found, columns = switch.belonging(switch.tree(site), mine)
        return [item["name"] for item in found], columns

    assert names() == (["Partial 1", "Homework", "Exam"], ["Participation"])
    assert names({"601"}) == (["Partial 2"], [])
    assert names({"999"}) == ([], [])
    fake.items.append(("4", "Quiz of partial 2", "605"))  # one activity of another period, or of none
    assert names() == (["Homework"], ["Participation"])
    fake.items = [("1", name, cmid) for _, name, cmid in fake.items]  # one list for the whole course, the usual gradebook
    assert names() == ([], [])


def test_the_switch_is_read_back_and_nothing_else_of_the_category_changes(moodle):
    fake, site = moodle
    assert not switch.counted(site, "3")
    switch.write(site, "3", count=True)
    assert switch.counted(site, "3") and switch.SWITCH not in fake.posts[-1] and fake.posts[-1]["aggregation"] == "13"
    assert fake.excluded == {"1": True, "2": True, "3": False, "4": True, "5": True}
    with pytest.raises(MoodleSourceError, match="changed in Moodle"):
        switch.write(site, "3", count=True)
    switch.write(site, "3", count=False)
    assert fake.excluded["3"] and len(fake.posts) == 2
    fake.keep = False
    with pytest.raises(MoodleSourceError, match="did not confirm"):
        switch.write(site, "3", count=True)
    fake.locked = True
    with pytest.raises(MoodleSourceError, match="fixed this setting"):
        switch.counted(site, "3")


@pytest.fixture
def asked(weighted_course, monkeypatch):  # noqa: F811
    client, course_id, period, activities, _token = weighted_course
    fake = Gradebook(None)
    with Session(engine) as sess:
        sess.get(Course, course_id).moodle_server = "virtual3"
        for activity in sess.exec(select(Activity).where(Activity.course_id == course_id)):
            activity.partial_id = period
        sess.commit()
    state = {"intent": "moodle_zeros", "client": client, "course": course_id, "period": period, "moodle": fake, "activities": activities}

    def generate(**kwargs):
        if kwargs["profile"].name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": "partials"}), calls=1)
        return gemini.AiResult(ok=True, text=json.dumps({"intent": state["intent"], "period": str(period)}), calls=1)

    @contextmanager
    def connect(idc, _identity, *, host):
        assert (idc, host) == (581, "virtual3.uach.mx")
        ensure_subprocess_capable_loop()
        with sync_playwright() as playwright:  # each job has its own thread, and a browser stays in one
            browser = playwright.chromium.launch(headless=True)
            fake.evaluate = browser.new_page().evaluate
            yield content_moodle.ContentMoodle(fake, fake.origin, idc, "k")
            browser.close()

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    monkeypatch.setattr(content_moodle, "connect", connect)
    monkeypatch.setattr("musai.automation.credentials.resolve_for_professor", lambda professor, **_: object())
    return state


def ask(state, prompt="Count missing work as 0 in Moodle for Partial 1"):
    with Session(engine) as sess:
        state["csrf"] = routes_content._csrf(sess.get(Course, state["course"]).professor_id, state["course"])
    sent = state["client"].post(f"/courses/{state['course']}/content-assistant/propose", data={"csrf": state["csrf"], "prompt": prompt})
    assert sent.status_code == 200, sent.text[:300]
    job = wait(OWNER)
    assert job["result"]["ok"], job["result"]
    return job


def approve(state, job):
    return state["client"].post(f"/courses/{state['course']}/content-assistant/{job['id']}/missing-work/apply",
                                data={"csrf": state["csrf"]}, headers={"HX-Request": "true"})


def test_a_period_counts_its_missing_work_after_approve_and_can_go_back(asked):
    fake = asked["moodle"]
    job = ask(asked)
    card, text = job["result"]["missing_work"], job["result"]["answer"]["text"]
    assert [item["name"] for item in card["categories"]] == ["Partial 1", "Homework", "Exam"] and fake.posts == []
    assert "**Partial 1** · count missing work as 0" in text and "“Homework”" in text and "Participation" in text and "is over" in text
    assert 'data-missing-work-apply' in asked["client"].get(f"/courses/{asked['course']}/content-assistant/{job['id']}").text
    assert approve(asked, job).status_code == 200
    done = wait(OWNER, kind=chat.KIND)
    assert done["result"]["ok"] and fake.excluded == {"1": True, "2": False, "3": False, "4": False, "5": True}
    path = f"/courses/{asked['course']}/content-assistant/{job['id']}/missing-work"
    assert "Saved in Moodle" in asked["client"].get(path + "/status").text
    approve(asked, job)  # pressed twice: one job
    assert len(fake.posts) == 3
    with Session(engine) as sess:
        rows = sess.exec(select(AuditLog).where(AuditLog.action == "missing_work_written", AuditLog.target == f"course:{asked['course']}")).all()
        assert len(rows) == 1 and not rows[0].dry_run
        told = course_history.events(sess, sess.get(Course, asked["course"]), 1)
    assert [(event.say, event.values["period"]) for event in told if event.say.startswith("moodle_")] == [("moodle_zeros", "Partial 1")]
    assert "already counts missing work" in ask(asked)["result"]["answer"]["text"]
    asked["intent"] = "moodle_blanks"
    back = ask(asked, "Stop counting missing work as 0 in Moodle for Partial 1")
    assert len(back["result"]["missing_work"]["categories"]) == 3
    approve(asked, back)
    wait(OWNER, kind=chat.KIND)
    assert all(fake.excluded.values())


def test_a_gradebook_in_one_list_is_said_plainly_and_a_changed_card_is_refused(asked):
    fake = asked["moodle"]
    job = ask(asked)
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, asked["course"])
        professor = sess.get(Professor, course.professor_id)
    card = job["result"]["missing_work"]
    assert chat.check(card, course, professor, job["id"])
    assert not chat.check({**card, "categories": [{"id": "1", "name": "English"}]}, course, professor, job["id"])
    assert not chat.check({**card, "count": False}, course, professor, job["id"]) and not chat.check(card, course, professor, job["id"] + 1)
    fake.items = [("1", name, cmid) for _, name, cmid in fake.items]
    result = ask(asked)["result"]
    assert "missing_work" not in result and "has no category with only Partial 1's activities" in result["answer"]["text"]
    with Session(engine) as sess:
        for activity in sess.exec(select(Activity).where(Activity.course_id == asked["course"])):
            activity.moodle_cmid = None
        assert sess.get(Partial, asked["period"])
        sess.commit()
    assert "no Moodle activities in Partial 1" in ask(asked)["result"]["answer"]["text"] and fake.posts == []


def test_it_stops_at_the_first_category_moodle_does_not_confirm(asked):
    fake = asked["moodle"]
    job = ask(asked)
    fake.keep = False
    approve(asked, job)
    run = wait(OWNER, status="failed", kind=chat.KIND)["result"]
    assert (run["ok"], run["saved"], run["total"]) == (False, 0, 3) and len(run["failures"]) == 1 and len(fake.posts) == 1
    shown = asked["client"].get(f"/courses/{asked['course']}/content-assistant/{job['id']}/missing-work/status").text
    assert "Partial 1" in shown and "did not confirm the change" in shown


def test_a_card_that_can_be_offered_can_be_approved(asked, monkeypatch):
    """In the owner's testing space the card was offered and its Approve refused, in silence (December 25, 2026)."""
    job = ask(asked)
    with Session(engine) as sess:
        sess.get(Course, asked["course"]).moodle_env = "staging"
        sess.commit()
    for module in ("musai.moodle_spaces", "musai.web.deps"):
        monkeypatch.setattr(f"{module}.capacitacion_testing", lambda professor, course: True)
    monkeypatch.setattr("musai.web.deps.capacitacion_access", lambda professor, sess=None: True)
    path = f"/courses/{asked['course']}/content-assistant/{job['id']}"
    assert approve(asked, job).status_code == 200
    assert asked["client"].get(path + "/missing-work/status").status_code != 409
    assert asked["client"].post(path + "/student-dates/apply", data={"csrf": asked["csrf"]}, headers={"HX-Request": "true"}).status_code == 200
    monkeypatch.setattr("musai.moodle_spaces.capacitacion_testing", lambda professor, course: False)
    from musai.assistant import course_partials, course_passing

    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, asked["course"])
        professor = sess.get(Professor, course.professor_id)
    said = course_passing.propose(professor=professor, course=course, prompt="this is a graduate course", lang="en", chat_job=job["id"])
    assert "passing" not in said and said["answer"]["text"] == course_partials.UNAVAILABLE
