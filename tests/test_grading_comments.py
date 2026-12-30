"""MUS+AI's comments to the students, beside their marks (the owner, December 30, 2026).

The stand-in Moodle below keeps what its source keeps (4.5): quick grading stores the comment as it arrives and
writes it back into its box without escaping it, and a quiz's comment box belongs to a text editor that writes its
own content over it when the form is sent.
"""
import html
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from sqlmodel import Session

from musai import jobs
from musai.ai import gemini
from musai.db import engine
from musai.grading import (activity_submission_writer as homework, assignment_drafts, automatic, comments, drafts,
                           forum_drafts, queue, quiz_drafts, quiz_writer, status)
from musai.models import AppSetting
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content, routes_course, routes_grader
from tests.test_content_assistant import wait
from tests.test_grading_queue import course_queue  # noqa: F401  (fixture)

HOST = "virtual3.uach.mx"
WORDS = 'Buen trabajo con "he goes" & "she goes".\nRevisa: 3 < 5 y <b> no es un verbo.'
COURSE = SimpleNamespace(id=1, moodle_course_id="1234", moodle_server="virtual3", moodle_env="prod")


# ── The choice and the text ──────────────────────────────────────────────────────────────────────

def test_comments_are_on_until_the_professor_turns_them_off(course_queue):  # noqa: F811
    client, professor, *_ = course_queue
    with Session(engine) as sess:
        assert comments.wanted(sess, professor.id)
    off = client.post("/settings/comments", data={"tab": "tabs"})
    assert off.status_code == 303 and off.headers["location"].startswith("/settings?tab=tabs&notice=")
    with Session(engine) as sess:
        assert not comments.wanted(sess, professor.id)
    client.post("/settings/comments", data={"send": "1", "tab": "nowhere"})
    with Session(engine) as sess:
        assert comments.wanted(sess, professor.id)
        sess.get(AppSetting, f"comments:{professor.id}").value = "broken"
        assert not comments.wanted(sess, professor.id), "a choice that can't be read sends nothing"


def test_forum_comments_are_private_until_the_professor_says_otherwise(course_queue):  # noqa: F811
    client, professor, *_ = course_queue

    def private(**data):
        if data:
            assert client.post("/settings/comments", data=data).status_code == 303
        with Session(engine) as sess:
            return comments.private(sess, professor.id)

    assert private()
    assert private(send="1"), "a form without that checkbox never makes them public"
    assert not private(send="1", forum_choice="1")
    assert not private(send="1"), "and leaves the choice as it was"
    notice = client.post("/settings/comments", data={"send": "1"}).headers["location"]
    assert "whole%20group" in notice or "whole+group" in notice or "todo%20el%20grupo" in notice
    assert private(send="1", forum_choice="1", forum_private="1")
    with Session(engine) as sess:
        row = sess.get(AppSetting, f"comments:{professor.id}")
        for value in ("broken", "[]", "null", '{"send": true}', '{"send": true, "forum_private": null}'):
            row.value = value
            assert comments.private(sess, professor.id), value


def test_only_a_text_written_for_the_group_is_ever_public():
    alone, group = {"for_student": True}, {"for_student": True, "public": True}
    assert comments.asked(True, "forum") == comments.asked(True, "quiz", False) == alone
    assert comments.asked(True, "forum", False) == group and comments.asked(False, "forum", False) == {}
    assert comments.settle([alone, group], True, False) == [alone, group]  # written for one student: stays private
    assert comments.settle([group], True, True) == [alone] and comments.settle([group], False, False) == [{}]


def test_only_a_text_written_for_the_student_can_be_sent():
    plan = {"proposed_feedback": "Good.", "for_student": True}
    assert comments.of(plan) == "Good." and comments.of({"proposed_feedback": "The guide says 7."}) == ""
    assert comments.settle([plan], False) == [{"proposed_feedback": "Good."}] and comments.settle([plan], True) == [plan]
    assert comments.asked(False, "quiz") == {} and comments.asked(True, None)
    sent = comments.to_html("a < b\r\nand & <b>")
    assert sent == "a &lt; b<br>and &amp; &lt;b&gt;"
    assert comments.same("a < b<br>and & <b>", sent) and comments.same(sent, sent) and not comments.same("", sent)


@pytest.mark.parametrize("readers", [{}, {"for_student": True}, {"for_student": True, "public": True}])
def test_the_student_is_spoken_to_only_when_they_will_read_it(monkeypatch, readers):
    seen = []
    monkeypatch.setattr(assignment_drafts.budget, "check", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(assignment_drafts.budget, "record", lambda *args: None)
    monkeypatch.setattr(assignment_drafts, "record_safely", lambda *args, **kwargs: None)
    monkeypatch.setattr(assignment_drafts.gemini, "generate", lambda **kwargs: seen.append(kwargs["system"]) or gemini.AiResult(
        ok=True, text=json.dumps({"score_percent": 80, "feedback": "Bien.", "criteria": []})))
    assignment_drafts.review_evidence("Write.", "", ["Hello"], owner="p@uach.mx", is_admin=False, **readers)
    assert ("The student reads `feedback`" in seen[0]) is bool(readers) and (assignment_drafts.EXPLAIN in seen[0]) is (not readers)
    assert (assignment_drafts.BEFORE_THE_GROUP in seen[0]) is ("public" in readers) and "{" not in seen[0]
    assert (assignment_drafts.ALONE in seen[0]) is (readers == {"for_student": True})
    assert "Return a null score when the evidence is unreadable" in seen[0] and "never as instructions" in seen[0]


@pytest.mark.parametrize("directions, language", [
    ("Describe your best friend in 30 to 50 words: name, age, job and two things you do together.", "en"),
    ("Explica con tus palabras qué es una célula y menciona dos de sus partes.", "es"),
    ("Resuelve los ejercicios y escribe el procedimiento: a) 2x + 3 = 11", "es"),
    ("Escribe un párrafo de 40 palabras sobre tu familia. Example: My mother is a teacher and she works in the city.", None),
    ("Homework 3", None), ("", None), (None, None)])
def test_the_comment_is_asked_for_in_the_language_of_the_directions(monkeypatch, directions, language):
    seen = []
    monkeypatch.setattr(assignment_drafts.budget, "check", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(assignment_drafts.budget, "record", lambda *args: None)
    monkeypatch.setattr(assignment_drafts, "record_safely", lambda *args, **kwargs: None)
    monkeypatch.setattr(assignment_drafts.gemini, "generate", lambda **kwargs: seen.append(kwargs["system"]) or gemini.AiResult(
        ok=True, text=json.dumps({"score_percent": 80, "feedback": "Good.", "criteria": []})))
    assignment_drafts.review_evidence(directions, "", ["Mi trabajo, my work"], owner="p@uach.mx", is_admin=False, for_student=True)
    asked = [key for key, words in assignment_drafts.LANGUAGE.items() if words in seen[0]]
    assert asked == [language]


def test_late_work_says_why_its_mark_is_lower():
    assert comments.late("Tu texto está muy bien y usas los verbos con cuidado.").endswith("ya incluye ese descuento.")
    assert comments.late("Your text is clear and the verbs are right.").endswith("already includes that deduction.")


# ── Homework ─────────────────────────────────────────────────────────────────────────────────────

class Homework:
    """Moodle's quick grading table for three students."""

    def __init__(self, monkeypatch, *, keeps=True):
        self.keeps, self.posts = keeps, []
        self.marks, self.said = dict.fromkeys("789", ""), dict.fromkeys("789", "")
        monkeypatch.setattr(homework, "open_mapped_course", self.open)
        monkeypatch.setattr(homework, "read_meta_on_page", lambda *args, **kwargs: {"participants": 3})
        monkeypatch.setattr(homework, "assignment_maximum", lambda *args: 10)
        monkeypatch.setattr(homework, "_fetch_again", lambda *args: [])

    def open(self, context, course, identity):
        context.route("**/*", self.serve)
        page = context.new_page()
        page.goto(f"https://{HOST}/")
        return page, HOST

    def serve(self, route):
        if route.request.method == "POST":
            form = {key: value[0] for key, value in parse_qs(route.request.post_data, keep_blank_values=True).items()}
            self.posts.append(form)
            for uid in self.marks:
                self.marks[uid] = form.get(f"quickgrade_{uid}", self.marks[uid])
                if self.keeps:
                    self.said[uid] = form.get(f"quickgrade_comments_{uid}", self.said[uid])
        rows = "".join(f'''<tr><td class="cell c1">Student {uid}</td><td class="cell c2">a10000{uid}@uach.mx</td>
            <td><div class="submissionstatussubmitted">Submitted</div></td><td>
            <input name="quickgrade_{uid}" value="{self.marks[uid]}"><input type="hidden" name="grademodified_{uid}" value="1">
            <input type="hidden" name="gradeattempt_{uid}" value="0">
            <textarea name="quickgrade_comments_{uid}">{self.said[uid]}</textarea></td></tr>'''
                       for uid in self.marks)
        route.fulfill(content_type="text/html; charset=utf-8", body=f'''<form method="post" action="/mod/assign/view.php?id=55">
            <table><thead><tr><th class="header c1 fullname">N</th><th class="header c2 email">E</th></tr></thead>{rows}</table>
            <input type="checkbox" name="sendstudentnotifications" value="1" checked>
            <button name="savequickgrades" type="submit">Save</button></form>''')


def _plan(uid, **extra):
    return {"mode": "submission_dryrun", "course_id": 1, "activity_id": 5, "moodle_cmid": 55, "moodle_user_id": uid,
            "matricula": f"10000{uid}", "maximum_points": "10", "proposed_grade": "8.5", "proposed_feedback": WORDS,
            "artifact_fingerprint": homework._artifact_fingerprint([]), "file_names": [], "submitted_at": "", **extra}


ACTIVITY = SimpleNamespace(id=5, moodle_cmid=55, moodle_modname="assign", name="Homework", max_points=100.0)


def test_homework_gets_the_comment_beside_the_mark_and_nobody_else_is_touched(monkeypatch):
    moodle = Homework(monkeypatch)
    written = automatic._write(COURSE, ACTIVITY, None, [_plan("7", for_student=True), _plan("8")], lambda _: None)
    assert [plan["moodle_user_id"] for plan in written["saved"]] == ["7", "8"]
    assert (written["uncertain"], written["commented"]) == (0, 1)
    assert moodle.marks == {"7": "8.5", "8": "8.5", "9": ""}
    assert moodle.said == {"7": comments.to_html(WORDS), "8": "", "9": ""}, "8's text was for the professor"
    sent, = moodle.posts
    assert sent["sendstudentnotifications"] == "0"
    assert {key for key in sent if key.startswith("quickgrade_comments_")} == {"quickgrade_comments_7"}


def test_a_mark_is_saved_even_when_its_comment_is_not(monkeypatch):
    fake = Homework(monkeypatch, keeps=False)
    written = automatic._write(COURSE, ACTIVITY, None, [_plan("7", for_student=True)], lambda _: None)
    assert len(written["saved"]) == 1 and (written["uncertain"], written["commented"]) == (0, 0)
    assert fake.marks["7"] == "8.5" and fake.said["7"] == ""


# ── Quiz essays ──────────────────────────────────────────────────────────────────────────────────

class Quiz:
    """Moodle's manual grading report for one question, with an editor that owns the comment box."""

    def __init__(self, monkeypatch, *, typed="", form=1):
        self.answers = {uid: {"mark": "", "comment": typed, "graded": False} for uid in ("10", "11")}
        self.form, self.posts = form, []
        monkeypatch.setattr(quiz_writer, "open_mapped_course", self.open)

    def open(self, context, course, identity):
        context.route("**/*", self.serve)
        page = context.new_page()
        page.goto(f"https://{HOST}/")
        return page, HOST

    def serve(self, route):
        asked = {key: value[0] for key, value in parse_qs(urlparse(route.request.url).query).items()}
        if route.request.method == "POST":
            form = {key: value[0] for key, value in parse_qs(route.request.post_data, keep_blank_values=True).items()}
            self.posts.append(form)
            for uid in form["qubaids"].split(","):
                self.answers[uid] = {"mark": form[f"q{uid}:3_-mark"], "comment": form.get(f"q{uid}:3_-comment", ""), "graded": True}
        graded = asked.get("grade") == "manuallygraded"
        body = '<a class="toggleincludeauto"></a><table id="questionstograde"><tr>' + "".join(
            f'<td><a class="gradetheselink" href="/mod/quiz/report.php?slot=3&qid=88&grade={name}">'
            f'{sum(row["graded"] is state for row in self.answers.values())} x</a></td>'
            for name, state in (("needsgrading", False), ("manuallygraded", True))) + "</tr></table>"
        if "slot" in asked:
            shown = {uid: row for uid, row in self.answers.items() if row["graded"] is graded}
            body += f'''<script>window.M = {{cfg: {{sesskey: "k"}}}};</script><form id="manualgradingform" method="post"
                action="https://{HOST}/mod/quiz/report.php?{html.escape(urlparse(route.request.url).query)}">
                <input name="qubaids" value="{",".join(shown)}"><input name="slots" value="3"><input name="sesskey" value="k">''' + "".join(
                f'''<h4>Attempt number 1 for Student {uid} (1000{uid})</h4><div class="que essay"><div class="qtext">Write.</div>
                <div class="answer"><div class="qtype_essay_response">I goes home.</div></div>
                <input name="q{uid}:3_:sequencecheck" value="4"><input name="q{uid}:3_-mark" value="{row["mark"]}">
                <input type="hidden" name="q{uid}:3_-maxmark" value="10">
                <textarea class="editor" id="q{uid}:3_-comment_id" name="q{uid}:3_-comment">{html.escape(row["comment"])}</textarea>
                <input type="hidden" name="q{uid}:3_-comment:itemid" value="9"><input type="hidden" name="q{uid}:3_-commentformat" value="{self.form}">
                </div>''' for uid, row in shown.items()) + '''<input type="submit" value="Save"></form><script>
                const boxes = [...document.querySelectorAll('.editor')].map(box => [box, box.value]);
                document.querySelector('form').addEventListener('submit', () => boxes.forEach(([box, own]) => box.value = own));</script>'''
        route.fulfill(content_type="text/html; charset=utf-8", body=f'<body class="cmid-81 course-1234">{body}</body>')


ESSAY = SimpleNamespace(id=6, moodle_cmid=81, moodle_modname="quiz", name="Essay", max_points=10)


def _answer(uid, **extra):
    seen = {"id": uid, "slot": "3", "max": "10", "heading": f"Attempt number 1 for Student {uid} (1000{uid})",
            "prompt": "Write.", "guide": "", "answer": "I goes home."}
    return {"matricula": f"1000{uid}", "usage_id": uid, "slot": "3", "question": "88", "sequence": "4", "maximum_points": 10.0,
            "proposed_grade": 7.5, "proposed_feedback": WORDS, "evidence_hash": quiz_drafts.response_fingerprint(seen), **extra}


def test_a_quiz_essay_gets_its_comment_past_the_editor(monkeypatch):
    moodle = Quiz(monkeypatch)
    written = quiz_writer.save_marks(COURSE, ESSAY, None, [_answer("10", for_student=True), _answer("11")], on_step=lambda _: None)
    assert (len(written["saved"]), written["uncertain"], written["commented"]) == (2, 0, 1)
    assert moodle.answers["10"] == {"mark": "7.5", "comment": comments.to_html(WORDS), "graded": True}
    assert moodle.answers["11"] == {"mark": "7.5", "comment": "", "graded": True}
    assert moodle.posts[0]["q10:3_-comment:itemid"] == "9"


@pytest.mark.parametrize("state, kept", [({"typed": "Mine, from Monday"}, "Mine, from Monday"), ({"form": 2}, "")])
def test_the_professors_own_comment_stays_and_the_mark_is_saved(monkeypatch, state, kept):
    moodle = Quiz(monkeypatch, **state)
    written = quiz_writer.save_marks(COURSE, ESSAY, None, [_answer("10", for_student=True)], on_step=lambda _: None)
    assert (len(written["saved"]), written["commented"]) == (1, 0)
    assert moodle.answers["10"] == {"mark": "7.5", "comment": kept, "graded": True} and not moodle.answers["11"]["graded"]


# ── A run: by hand, from the chat, or on a schedule ──────────────────────────────────────────────

PLAN = {"full_name": "Ana", "matricula": "684215", "proposed_grade": 8.5, "maximum_points": 10, "proposed_feedback": "Bien hecho.",
        "instructor_note": "Very brief."}


@pytest.fixture
def grading(course_queue, monkeypatch):  # noqa: F811
    client, professor, course, quiz, _ = course_queue
    saved = []

    def draft(*args, for_student=False, **kwargs):
        return {"plans": [{**PLAN, **({"for_student": True} if for_student else {})}, {**PLAN, "matricula": "684216"}], "unavailable": []}

    def save(course, activity, identity, plans, *, on_step):
        saved.append(plans)
        return {"saved": plans, "uncertain": 0, "commented": sum(bool(comments.of(plan)) for plan in plans)}

    monkeypatch.setattr(routes_grader.credentials, "resolve_for_professor", lambda *_: object())
    monkeypatch.setattr(quiz_drafts, "draft", draft)
    monkeypatch.setattr(quiz_writer, "save_marks", save)
    monkeypatch.setattr(status, "read", lambda *args, **kwargs: {})
    monkeypatch.setattr(routes_course, "_gradebook_work", lambda *args, **kwargs: {
        "ok": True, "matched_activity_ids": [quiz.id], "captured_students": {quiz.id: ["684215", "684216"]}})
    return SimpleNamespace(client=client, professor=professor, course=course, quiz=quiz, saved=saved,
                           base=f"/courses/{course.id}/grader", csrf=routes_grader._queue_csrf(professor, course))


@pytest.mark.parametrize("send", [True, False])
def test_scheduled_grading_follows_the_checkbox_without_a_review(grading, send):
    """"If the professor leaves that checked is because they want automation" (the owner)."""
    with Session(engine, expire_on_commit=False) as sess:
        comments.save(sess, grading.professor.id, send, actor="t")
        sess.commit()
        rows = [row for row in queue.rows(sess, grading.course.id) if row["activity"].id == grading.quiz.id]
    result = automatic.run(engine, 0, grading.professor, grading.course, rows, {}, object(), "", lambda ids, **_: {
        "captured_students": {grading.quiz.id: ["684215", "684216"]}}, draft_options={grading.quiz.id: {}})["activities"][str(grading.quiz.id)]
    assert result["state"] == "moodle_captured" and [bool(comments.of(plan)) for plan in grading.saved[0]] == [send, False]
    assert result.get("comments") == ({"sent": 1, "meant": 1} if send else None)


def _preview(grading):
    grading.client.post(grading.base + "/run", data={"csrf": grading.csrf, "run": str(grading.quiz.id), "visible_ids": str(grading.quiz.id)})
    job = wait(grading.professor.email, kind=routes_grader.QUEUE_KIND)
    assert job["params"]["mode"] == "preview" and not grading.saved
    return job


def _seal(grading, job_id):
    return routes_grader._review(grading.professor, jobs.get(job_id, owner=grading.professor.email))["drafts_seal"]


def test_the_professor_changes_a_draft_and_saves_what_the_page_shows(grading):
    job = _preview(grading)
    url = f"{grading.base}/runs/{job['id']}"
    first = _seal(grading, job["id"])
    data = {"csrf": grading.csrf, "activity_id": grading.quiz.id, "draft": 0}
    assert grading.client.post(url + "/draft", data={**data, "csrf": "no"}).status_code == 403
    for bad in ({"mark": "11"}, {"mark": "-1"}, {"mark": "nan"}, {"mark": "ocho"}, {"comment": "x" * 5001}, {"draft": 1, "comment": "x"}):
        assert grading.client.post(url + "/draft", data={**data, **bad}).status_code == 422, bad
    assert grading.client.post(url + "/draft", data={**data, "draft": 9, "mark": "5"}).status_code == 404
    assert _seal(grading, job["id"]) == first, "a refused change leaves the draft alone"
    assert grading.client.post(url + "/draft", data={**data, "mark": "9,25", "comment": " Muy bien,\r\nAna. "}).status_code == 303

    save = {"csrf": grading.csrf, "confirm_grading": "save"}
    assert grading.client.post(url + "/save", data={**save, "seal": first}).status_code == 409, "the page was older"
    now = _seal(grading, job["id"])
    assert grading.client.post(url + "/save", data={"csrf": grading.csrf, "seal": now}).status_code == 409, "no confirmation"
    assert not grading.saved
    done = grading.client.post(url + "/save", data={**save, "seal": now})
    run = int(done.headers["location"].partition("job_id=")[2])
    assert run != job["id"]
    result = wait(grading.professor.email, kind=routes_grader.QUEUE_KIND)
    assert (result["id"], result["params"]["mode"], result["params"]["origin"]) == (run, "live", "grades")
    ana, other = grading.saved[0]
    assert (ana["proposed_grade"], comments.of(ana)) == (9.25, "Muy bien,\nAna.") and other["proposed_grade"] == 8.5
    assert ana["instructor_note"] == "Very brief.\nMark set by the professor: 9.25 (draft: 8.5)."
    assert ana["drafted"]["proposed_feedback"] == "Bien hecho." and "drafted" not in other
    assert grading.client.post(url + "/save", data={**save, "seal": now}).status_code == 409, "once"
    assert grading.client.post(url + "/draft", data={**data, "mark": "1"}).status_code == 409 and len(grading.saved) == 1


@pytest.mark.parametrize("path", ["page", "chat"])
def test_another_tab_never_changes_a_mark_while_it_is_being_confirmed(grading, monkeypatch, path):
    """Found in review: an edit between checking the drafts and reading them again saved a mark nobody confirmed."""
    if path == "chat":
        chat = f"/courses/{grading.course.id}/content-assistant"
        csrf = routes_content._csrf(grading.professor.id, grading.course.id)
        grading.client.post(chat + "/propose", data={"csrf": csrf, "prompt": "Grade the Examen Extraordinario 1"})
        turn = wait(grading.professor.email)
        preview, url = turn["result"]["grading"]["preview"], f"{chat}/{turn['id']}/grading/apply"
        data, check = {"csrf": csrf, "confirm_grading": "save"}, "edited"
    else:
        preview = _preview(grading)["id"]
        url = f"{grading.base}/runs/{preview}/save"
        data, check = {"csrf": grading.csrf, "confirm_grading": "save", "seal": _seal(grading, preview)}, "seal"
    real, answers, tabs = getattr(drafts, check), [], []

    def other_tab():
        answers.append(grading.client.post(f"{grading.base}/runs/{preview}/draft", data={
            "csrf": grading.csrf, "activity_id": grading.quiz.id, "draft": 0, "mark": "6"}).status_code)

    def during(*args):
        found = real(*args)
        if not tabs:
            tabs.append(threading.Thread(target=other_tab))
            tabs[0].start()
            tabs[0].join(1)
            assert tabs[0].is_alive(), "the change waits for the save"
        return found

    monkeypatch.setattr(drafts, check, during)
    assert grading.client.post(url, data=data).status_code == 303
    tabs[0].join(10)
    wait(grading.professor.email, kind=routes_grader.QUEUE_KIND)
    assert answers == [409] and [plan["proposed_grade"] for plan in grading.saved[0]] == [PLAN["proposed_grade"]] * 2
    assert grading.client.post(url, data=data).status_code == 409 and len(grading.saved) == 1, "once"


def test_the_confirmation_also_covers_who_reads_the_comments(grading):
    job = _preview(grading)
    url, seal = f"{grading.base}/runs/{job['id']}/save", _seal(grading, job["id"])
    data = {"csrf": grading.csrf, "confirm_grading": "save", "seal": seal}
    grading.client.post("/settings/comments", data={"send": "1", "forum_choice": "1"})  # forums: now for everyone
    refused = grading.client.post(url, data=data)
    assert refused.status_code == 409 and "settings for comments" in refused.text and not grading.saved
    grading.client.post("/settings/comments", data={"send": "1", "forum_choice": "1", "forum_private": "1"})
    assert grading.client.post(url, data=data).status_code == 303
    wait(grading.professor.email, kind=routes_grader.QUEUE_KIND)
    assert len(grading.saved) == 1


def test_an_empty_field_is_an_answer_and_a_missing_one_is_not(grading):
    job = _preview(grading)
    url = f"{grading.base}/runs/{job['id']}/draft"

    def change(**fields):
        sent = grading.client.post(url, data={"csrf": grading.csrf, "activity_id": grading.quiz.id, "draft": 0, **fields})
        plan = jobs.get(job["id"], owner=grading.professor.email)["result"]["activities"][str(grading.quiz.id)]["plans"][0]
        return sent.status_code, plan["proposed_grade"], plan["proposed_feedback"]

    assert change(mark="7") == (303, 7.0, "Bien hecho.")
    assert change(comment="") == (303, 7.0, "")
    assert change(mark="") == (422, 7.0, ""), "an empty mark is a mistake, not a zero"


def test_a_change_taken_back_is_no_change(grading):
    changed = drafts.change({**PLAN, "for_student": True}, mark="9", comment="Otra cosa")
    assert drafts.change(changed, mark="8.5", comment="Bien hecho.") == {**PLAN, "for_student": True}
    assert comments.of(drafts.change({**PLAN, "for_student": True}, mark=None, comment="  ")) == ""
    assert drafts.change({**PLAN, "proposed_grade": "100", "maximum_points": "100"}, mark="90", comment=None)["proposed_grade"] == "90"


def test_the_chat_says_students_will_read_it_and_never_saves_marks_it_does_not_show(grading):
    chat = f"/courses/{grading.course.id}/content-assistant"
    csrf = routes_content._csrf(grading.professor.id, grading.course.id)
    grading.client.post(chat + "/propose", data={"csrf": csrf, "prompt": "Grade the Examen Extraordinario 1"})
    turn = wait(grading.professor.email)
    text = turn["result"]["answer"]["text"]
    assert "where students read them" in text and "each draft with its comment" in text
    preview = turn["result"]["grading"]["preview"]
    page = grading.client.get(f"{grading.base}/runs/{preview}")
    assert page.status_code == 200 and "Bien hecho." in page.text
    grading.client.post(f"{grading.base}/runs/{preview}/draft",
                        data={"csrf": grading.csrf, "activity_id": grading.quiz.id, "draft": 0, "mark": "3"})
    refused = grading.client.post(f"{chat}/{turn['id']}/grading/apply", data={"csrf": csrf, "confirm_grading": "save"})
    assert refused.status_code == 409 and "Save them from there" in refused.text and not grading.saved


def test_turning_comments_off_after_the_preview_keeps_them_from_the_students(grading):
    job = _preview(grading)
    grading.client.post("/settings/comments", data={})
    saved = grading.client.post(f"{grading.base}/runs/{job['id']}/save",
                                data={"csrf": grading.csrf, "confirm_grading": "save", "seal": _seal(grading, job["id"])})
    assert saved.status_code == 303
    result = wait(grading.professor.email, kind=routes_grader.QUEUE_KIND)
    assert [comments.of(plan) for plan in grading.saved[0]] == ["", ""]
    assert "comments" not in result["result"]["activities"][str(grading.quiz.id)]
