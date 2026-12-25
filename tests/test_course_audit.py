"""The audit of a whole course: what it reads, what it says, and when it runs (the owner, December 25, 2026)."""
from contextlib import nullcontext
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from musai import i18n
from musai.ai import gemini
from musai.assistant import course_audit, course_reader
from musai.coursebuild import audit_look, audit_rules
from musai.coursebuild.audit_look import Look
from musai.db import engine
from musai.models import Course
from musai.web.app import app
from musai.web import routes_content
from tests.test_backups_chat import _ask
from tests.test_course_questions import REAL_ROUTE

NOW = datetime(2027, 1, 20)


def date(name, day):
    """A form's date as Moodle sends it; None is a date that is off, whose fields still show this moment."""
    when = day or NOW
    parts = {"year": when.year, "month": when.month, "day": when.day, "hour": when.hour, "minute": when.minute}
    return {f"{name}[enabled]": "1" if day else "0", **{f"{name}[{part}]": str(value) for part, value in parts.items()}}


def quiz(name, closes=None, opens=None, attempts="2", minutes=45, answers=("closed",)):
    return {"modulename": "quiz", "name": name, "attempts": attempts, "timelimit[enabled]": str(int(bool(minutes))),
            "timelimit[number]": str(minutes), **date("timeopen", opens), **date("timeclose", closes),
            **{f"rightanswer{at}": str(int(at in answers)) for at in ("immediately", "open", "closed")}}


def task(name, due=None, graded=True, criteria=True):
    return {"modulename": "assign", "name": name, "grade[modgrade_type]": "point" if graded else "none", "criteria": criteria,
            **date("allowsubmissionsfromdate", None), **date("duedate", due), **date("cutoffdate", None)}


def page(name="Unit 1", **more):
    return {"name": name, "where": name, "url": "", "sideways": 0, "above": 0, "small": [], "pale": [], "broken": [], "silent": 0,
            "links": [], "media": [], "leftover": [], **more}


def course(forms=(), pages=(), sections=(), others=(), **more):
    activities = [{"id": str(i), "name": form["name"], "module": form["modulename"], "tab": "Unit 1", "visible": True, "locked": False}
                  for i, form in enumerate(forms, 10)]
    good = [{"id": "1", "name": "Dudas", "module": "forum", "tab": "Unit 1", "visible": True, "locked": False}]
    return Look(course_id="7", origin="https://aulas1.uach.mx", format="onetopic", welcome=True, starts=datetime(2027, 1, 25),
                ends=datetime(2027, 5, 23, 23, 59), forms={str(i): form for i, form in enumerate(forms, 10)}, pages=list(pages),
                sections=[{"id": "1", "number": 1, "name": "Cómo se califica", "visible": True, "count": 3, "text": True}, *sections],
                activities=[*good, *activities, *others], **more)


def found(*args, **kwargs):
    return {f.key: f for f in audit_rules.findings(course(*args, **kwargs), now=NOW)}


FEB = datetime(2027, 2, 28, 23, 59)
PRACTICE = quiz("Practice", FEB, attempts="0", minutes=0, answers=("immediately", "open", "closed"))


def test_a_good_course_has_nothing_to_fix():
    assert found([quiz("Examen 1", FEB), PRACTICE, task("Ensayo", datetime(2027, 2, 7))], [page()]) == {}


@pytest.mark.parametrize(("form", "key"), [
    (quiz("Examen 1", FEB, answers=("immediately", "open", "closed")), "answers_leak"),
    (quiz("Examen 1", None), "answers_never"),
    (quiz("Examen 1", FEB, minutes=0), "exam_limits"),
    (quiz("Examen 1", FEB, attempts="0"), "exam_limits"),
    (quiz("Tarea en línea", None), "no_dates"),
    (quiz("Tarea en línea", datetime(2026, 11, 29)), "old_dates"),
    (quiz("Tarea en línea", FEB, opens=datetime(2027, 3, 5)), "backwards"),
    (quiz("Tarea en línea", datetime(2027, 6, 30)), "after_end"),
    (quiz("Tarea en línea", datetime(2027, 3, 28)), "in_break"),
    (task("Ensayo", FEB, criteria=False), "criteria"),
    (task("Ensayo"), "no_dates"),
])
def test_each_setting_that_deserves_a_word(form, key):
    result = found([form, PRACTICE])
    assert set(result) == {key} and result[key].names == (form["name"],)


@pytest.mark.parametrize("form", [
    PRACTICE, task("Presentación", graded=False, criteria=False),
    quiz("Práctica para el examen", None, attempts="0", minutes=0, answers=("immediately", "open", "closed"))])
def test_practice_and_ungraded_work_are_left_alone(form):
    assert found([form, PRACTICE]) == {}


def test_a_course_that_is_over_is_told_once_and_only_as_something_to_do_later():
    forms = [quiz(f"Quiz {n}", datetime(2026, 11, 29)) for n in range(8)]
    look = course([*forms, PRACTICE])
    look.starts = None
    result = audit_rules.findings(look, now=NOW)
    assert [(f.key, f.level, len(f.names)) for f in result] == [("past", "better", 8)]


def test_most_work_due_the_same_day():
    result = found([quiz(f"Quiz {n}", FEB) for n in range(7)] + [task("Ensayo", datetime(2027, 4, 11)), PRACTICE])
    assert set(result) == {"same_day"} and len(result["same_day"].names) == 8 and result["same_day"].day == datetime(2027, 2, 28)


def test_what_a_page_shows():
    hidden = {"id": "99", "name": "Examen extra", "module": "quiz", "tab": "Unit 1", "visible": False, "locked": False}
    at = "https://aulas1.uach.mx"
    result = found(pages=[page("A", broken=["x.png"], sideways=60), page("B", links=[f"{at}/mod/quiz/view.php?id=99"], silent=2),
                          page("C", links=[f"{at}/course/view.php?id=7&section=4", f"{at}/mod/forum/view.php?id=1", f"{at}/course/view.php?id=8&section=4"]),
                          page("D", links=[f"{at}/mod/page/view.php?id=12345"], leftover=["@@PLUGINFILE@@"], small=["x"], pale=["y"])],
                   others=[hidden], sections=[{"id": "4", "number": 4, "name": "Oculta", "visible": False, "count": 0, "text": False}])
    assert {key: f.names for key, f in result.items()} == {
        "broken": ("A",), "sideways": ("A",), "silent": ("B",), "doors": ("B", "C", "D"), "leftover": ("D",), "small": ("D",), "pale": ("D",)}


def test_ideas_only_for_what_is_missing_and_at_most_three():
    look = Look(format="onetopic", activities=[{"id": "1", "name": "Examen 1", "module": "quiz", "tab": "T", "visible": True, "locked": False}],
                forms={"1": quiz("Examen 1", FEB)}, sections=[{"id": "1", "number": 1, "name": "Unidad 1", "visible": True, "count": 1, "text": False}])
    result = audit_rules.findings(look, now=NOW)
    assert [f.key for f in result] == ["welcome", "guide", "practice"] and {f.level for f in result} == {"idea"}


def test_the_serious_things_come_first_and_every_sentence_is_whole_in_both_languages():
    forms = [task("Ensayo", criteria=False), quiz("Examen 1", None, answers=("immediately",)), quiz("Examen 2", None, answers=("immediately",))]
    look = course(forms, [page("A", broken=["x"])], left_out={"pages": 4})
    for lang, title, sentence in (("en", "**To fix**", "“Examen 1”, “Examen 2”"), ("es", "**Por corregir**", "Los alumnos pueden ver las respuestas correctas")):
        turn = course_audit.report(look, audit_rules.findings(look, now=NOW), lang)
        text = turn["answer"]["text"]
        assert title in text and sentence in text and "{" not in text and "4 p" in text
        assert text.index(title) < text.index("mejorar" if lang == "es" else "better")
        assert turn["audit"]["requests"] and turn["proposal"]["actions"] == [] and "Examen 1" in turn["proposal"]["message"]


def test_every_sentence_has_its_spanish():
    for words in course_audit.WORDS:
        assert i18n.translate(words, "es") != i18n.translate(words, "en"), words


@pytest.mark.parametrize("prompt", [
    "Audit this course", "audit my course, please", "Can you audit the whole course?", "audita el curso", "Audita mi curso como lo ve un alumno",
    "hazme una auditoría del curso", "Revisa todo el curso", "revisa mi curso como lo vería un estudiante", "check my whole course on a phone",
    "How does my course look on a phone?", "¿Cómo se ve mi curso en un celular?", "review this course as a student sees it"])
def test_a_plain_request_needs_no_ai(prompt):
    assert course_audit.asks(prompt)


@pytest.mark.parametrize("prompt", [
    "Audit Ana's grades", "revisa las tareas del curso", "revisa el quiz 3", "check my course for messages from Ana", "review Homework 2",
    "revisa mi curso y pon fechas nuevas", "how does the forum look on a phone?", "audita las calificaciones del parcial 1"])
def test_anything_else_goes_its_usual_way(prompt):
    assert not course_audit.asks(prompt)


def test_the_router_can_send_other_words_here(monkeypatch):
    monkeypatch.setattr(gemini, "generate", lambda **_k: gemini.AiResult(ok=True, text='{"kind": "audit"}'))
    assert REAL_ROUTE("¿Mi curso está listo para los alumnos?")[0] == course_reader.AUDIT


@pytest.mark.parametrize("budget_left", [True, False])
def test_the_chat_shows_it_without_ai_and_each_fix_waits_for_the_professor(my_course, sign_in, monkeypatch, budget_left):
    from musai.ai import budget
    from musai.coursebuild import content_moodle

    professor_id, sample_id = my_course
    with Session(engine, expire_on_commit=False) as sess:
        row = Course(semester_id=sess.get(Course, sample_id).semester_id, professor_id=professor_id, subject="Biología", group_code="AUD-1",
                     level=2, moodle_course_id="9046", moodle_server="virtual3")
        sess.add(row)
        sess.commit()
    course_id = row.id
    look = course([quiz("Examen 1", None), PRACTICE])
    monkeypatch.setattr(budget, "check", lambda *_a, **_k: (budget_left, None if budget_left else "monthly"))
    monkeypatch.setattr(gemini, "generate", lambda **_k: pytest.fail("the audit uses no AI"))
    monkeypatch.setattr(routes_content, "resolve_for_professor", lambda _professor: object())
    monkeypatch.setattr(content_moodle, "connect", lambda *_a, **_k: nullcontext(object()))
    monkeypatch.setattr(audit_look, "look", lambda _site, on_step: look)
    client = sign_in(TestClient(app))
    job = _ask(client, course_id, "Audit this course")
    assert job["result"]["ok"] and job["result"]["audit"]["requests"] == ["Set this closing date for “Examen 1”: "]
    page = client.get(f"/courses/{course_id}/workspace/content?proposal={job['id']}")
    assert "To fix" in page.text and 'data-chat-suggestion="Set this closing date for “Examen 1”: "' in page.text
    assert f"/{job['id']}/apply" not in page.text  # nothing to approve: it only tells


# ── the look, against a small Moodle of our own ───────────────────────────────

PAGES = {
    "/course/view.php?id=7&section=1": """<div role=main><div class=summary><p style="font-size:10px">Tiny words here</p>
        <p style="color:#ddd;background:#fff">Pale words here</p><p class="sr-only" style="font-size:9px">Not shown to anyone</p>
        <img src="/gone.png"><a href="/mod/quiz/view.php?id=21">Exam</a><a href="http://127.0.0.1:1/private">x</a><div style="width:900px">wide</div></div></div>""",
    "/mod/assign/view.php?id=20": "<div role=main><div class=no-overflow><p>Fine text to read</p></div></div>",
    "/mod/quiz/view.php?id=21": "<div role=main><div class=no-overflow>@@PLUGINFILE@@/a.png</div></div>",
}
FORM = """<form method=post action="/course/modedit.php"><input name=update value={id}><input name=modulename value={kind}><input name=name value="{name}">
  <input type=hidden name="duedate[enabled]" value=0><input type=checkbox name="duedate[enabled]" value=1 {on}><select name="duedate[day]"><option selected>7</select>
  <input name="duedate[month]" value=2><input name="duedate[year]" value=2027><input name="duedate[hour]" value=23><input name="duedate[minute]" value=59>
  <input type=checkbox name="rightanswerclosed" value=1 checked disabled><input type=checkbox name="rightansweropen" value=1>
  <textarea name="introeditor[text]">&lt;p&gt;Record your voice. Pronunciation: 5 points&lt;/p&gt;</textarea><input name=sesskey value=secret></form>"""


@pytest.fixture
def moodle():
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.command, self.path))
            body = PAGES.get(self.path)
            if self.path.startswith("/course/modedit.php?update="):
                cmid = self.path.split("=")[1]
                body = FORM.format(id=cmid, kind="assign" if cmid == "20" else "quiz", name=f"Activity {cmid}", on="checked" if cmid == "20" else "")
            self.send_response(200 if body is not None or self.path == "/" else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(f"<!doctype html><meta name=viewport content='width=device-width, initial-scale=1'><title>x</title>{body or ''}".encode())

        do_HEAD = do_POST = do_GET

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", asked
    server.shutdown()


def test_the_look_reads_settings_and_pages_and_writes_nothing(moodle):
    from playwright.sync_api import sync_playwright

    from musai.automation._loop import ensure_subprocess_capable_loop

    origin, asked = moodle
    ensure_subprocess_capable_loop()

    class Site:
        course_id = "7"

        def state(self):
            cm = lambda cmid, module, **more: {"id": cmid, "name": f"Activity {cmid}", "module": module, "sectionid": "s1", "visible": True, **more}
            return {"section": [{"id": "s1", "number": 1, "title": "Unit 1", "visible": True, "cmlist": ["20", "21", "22"]}],
                    "cm": [cm("20", "assign"), cm("21", "quiz"), cm("22", "quiz", visible=False)]}

        def course_form(self):
            return {"data": {"format": "onetopic", **{k: v for k, v in date("startdate", datetime.now()).items() if "enabled" not in k},
                             **{k: v for k, v in date("enddate", None).items() if "enabled" not in k}}}

    steps = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        site = Site()
        site.origin, site.page = origin, browser.new_page()
        site.page.goto(origin)
        look = audit_look.look(site, on_step=steps.append)
        browser.close()
    assert look.starts is None and look.ends is None  # Moodle shows this moment for a date nobody set
    assert set(look.forms) == {"20", "21"} and "sesskey" not in look.forms["20"]
    assert audit_look.moment(look.forms["20"], "duedate") == datetime(2027, 2, 7, 23, 59) and audit_look.moment(look.forms["21"], "duedate") is None
    assert look.forms["20"]["criteria"] and (look.forms["21"]["rightanswerclosed"], look.forms["21"]["rightansweropen"]) == ("1", "0")
    seen = {p["name"]: p for p in look.pages}
    assert set(seen) == {"Unit 1", "Activity 20", "Activity 21"} and not look.left_out
    unit = seen["Unit 1"]
    assert unit["small"] == ["Tiny words here"] and unit["pale"] == ["Pale words here"] and unit["silent"] == 1 and unit["sideways"] > 300
    assert unit["broken"] == [f"{origin}/gone.png"] and seen["Activity 21"]["leftover"] == ["@@PLUGINFILE@@"]
    fine = seen["Activity 20"]
    assert not (fine["small"] or fine["pale"] or fine["broken"] or fine["leftover"]) and fine["sideways"] <= 0
    assert {method for method, _path in asked} <= {"GET", "HEAD"} and not any("id=22" in path or "=22" in path for _method, path in asked)
    assert any("phone's screen" in step for step in steps)


def test_only_sites_on_the_internet_are_checked():
    assert audit_look._public("www.youtube.com") and audit_look._public("8.8.8.8")
    assert not any(map(audit_look._public, ("", "localhost", "127.0.0.1", "192.168.1.5", "10.0.0.2", "printer.local")))
