"""Other dates, more time or another attempt for one student (December 23, 2026).

Two halves: what is written in Moodle, against a small Moodle that answers with its real pages' shapes (measured on
virtual3 that day), and the chat: who, which activity, what changes, the card, and nothing written before Approve.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
from sqlmodel import Session, select

from musai import jobs
from musai.ai import gemini
from musai.assistant import course_dates, course_history, course_reader, course_student_dates as chat
from musai.automation.moodle_direct import MoodleSourceError
from musai.coursebuild import content_moodle
from musai.coursedates import overrides
from musai.db import engine
from musai.models import AuditLog, Course, Enrollment, Professor, ScheduledGradingRun, Student
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)

OWNER = "professor@uach.mx"
OPENS, CLOSES = datetime(2027, 3, 1), datetime(2027, 3, 7, 23, 55)
NOW = datetime(2027, 3, 5, 12)


# ── in Moodle ────────────────────────────────────────────────────────────────

class Moodle:
    """`overrides.php`, `overrideedit.php` and `overridedelete.php` for one assignment (7) and one quiz (8)."""
    origin = "https://moodle.test"

    def __init__(self, parse):
        self.people = {"11": "Ana Sofía López García, a363001@uach.mx", "12": "Juan Pérez Ruiz, a363002@uach.mx"}
        self.group = {"7": {"allowsubmissionsfromdate": OPENS, "duedate": CLOSES, "cutoffdate": CLOSES + timedelta(days=2)},
                      "8": {"timeopen": OPENS, "timeclose": CLOSES, "timelimit": 60, "attempts": "1"}}
        self.own, self.posts, self.keep, self.next = {"7": {}, "8": {}}, [], True, 260
        self.request, self.evaluate = SimpleNamespace(fetch=self.fetch), parse

    def fetch(self, url, *, method="GET", data=None, **_):
        path, query = urlsplit(url).path, dict(parse_qsl(urlsplit(url).query))
        sent = dict(parse_qsl(data or "", keep_blank_values=True))
        module, page = re.fullmatch(r"/mod/(assign|quiz)/(\w+)\.php", path).groups()
        given = {**query, **sent}
        cmid = given.get("cmid") or next(cm for cm, own in self.own.items() for item in own.values() if item["id"] == given["id"])
        assert (module == "quiz") == (cmid == "8")
        if method == "POST":
            self.posts.append(sent)
            return self.save(module, cmid, page, sent, path)
        html = {"overrides": self.table, "overrideedit": self.form, "overridedelete": self.confirm}[page](module, cmid, query.get("id"), path)
        return self.reply(200, html, url)

    def reply(self, status, html, url, **headers):
        return SimpleNamespace(status=status, ok=status == 200, url=url, headers=headers, text=lambda: html)

    def table(self, module, cmid, _id, _path):
        return "<table class='generaltable'><tbody>" + "".join(
            f"<tr><td><a href='{self.origin}/user/view.php?id={user}&course=9'>{self.people[user].split(',')[0]}*</a></td>"
            + (f"<td>{self.people[user].split(', ')[1]}</td>" if module == "quiz" else "")
            + f"<td><a href='{self.origin}/mod/{module}/overrideedit.php?id={item['id']}&action=duplicate'></a>"
              f"<a href='{self.origin}/mod/{module}/overrideedit.php?id={item['id']}'></a></td></tr><tr><td></td><td>x</td></tr>"
            for user, item in self.own[cmid].items()) + "</tbody></table>"

    def form(self, module, cmid, override, path, error=""):
        user = next((user for user, item in self.own[cmid].items() if item["id"] == override), None)
        has = {**self.group[cmid], **(self.own[cmid][user]["values"] if user else {})}

        def menu(name, options, chosen):
            return f"<select name='{name}'>" + "".join(f"<option value='{v}'{' selected' if str(v) == str(chosen) else ''}>{v}</option>" for v in options) + "</select>"

        fields = ""
        for name, value in has.items():
            if name == "attempts":
                fields += menu("attempts", range(11), value)
            elif name == "timelimit":
                fields += (f"<input name='timelimit[number]' value='{value or 0}'>" + menu("timelimit[timeunit]", (1, 60, 3600), 60)
                           + f"<input type='checkbox' name='timelimit[enabled]' value='1'{' checked' if value else ''}>")
            else:
                at = value or NOW
                fields += (f"<input type='checkbox' name='{name}[enabled]' value='1'{' checked' if value else ''}>"
                           + menu(f"{name}[day]", range(1, 32), at.day) + menu(f"{name}[month]", range(1, 13), at.month)
                           + menu(f"{name}[year]", range(2020, 2031), at.year) + menu(f"{name}[hour]", range(24), at.hour)
                           + menu(f"{name}[minute]", range(60), at.minute))
        who = (f"<input type='hidden' name='id' value='{override}'><input type='hidden' name='userid' value='{user}'>" if user else
               f"<input type='hidden' name='action' value='adduser'><input type='hidden' name='cmid' value='{cmid}'><select name='userid'>"
               "<option value=''>Elegir…</option>" + "".join(f"<option value='{key}'>{text}</option>" for key, text in self.people.items()
                                                              if module == "assign" or key not in self.own[cmid]) + "</select>")
        return (f"<form method='post' action='{self.origin}{path}'><input type='hidden' name='sesskey' value='k'>{who}{fields}{error}"
                "<input type='submit' name='submitbutton' value='Guardar'><input type='submit' name='againbutton' value='Otra'></form>")

    def confirm(self, module, cmid, override, path):
        return (f"<form method='get' action='{self.origin}/mod/{module}/overrides.php'><input name='cmid' value='{cmid}'></form>"
                f"<form method='post' action='{self.origin}{path}'><input type='hidden' name='id' value='{override}'>"
                "<input type='hidden' name='confirm' value='1'><input type='hidden' name='sesskey' value='k'><button>Continuar</button></form>")

    def save(self, module, cmid, page, sent, path):
        done = self.reply(303, "", self.origin + path, location=f"{self.origin}/mod/{module}/overrides.php?cmid={cmid}&mode=user")
        if page == "overridedelete":
            assert sent == {"id": sent["id"], "confirm": "1", "sesskey": "k"}
            self.own[cmid] = {user: item for user, item in self.own[cmid].items() if item["id"] != sent["id"]}
            return done
        assert sent["submitbutton"] == "Guardar" and "againbutton" not in sent
        new = {}
        for name in self.group[cmid]:
            if name == "attempts":
                new[name] = sent[name]
            elif name == "timelimit":
                new[name] = float(sent["timelimit[number]"]) if sent.get("timelimit[enabled]") == "1" else 0
            else:
                new[name] = datetime(*(int(sent[f"{name}[{part}]"]) for part in ("year", "month", "day", "hour", "minute"))) if sent.get(f"{name}[enabled]") == "1" else None
        differs = {name: value for name, value in new.items() if value != self.group[cmid][name]}
        if not differs:  # Moodle: "you must change at least one setting"
            return self.reply(200, self.form(module, cmid, sent.get("id"), path, "<span id='id_error_userid'>No</span>"), self.origin + path)
        if self.keep:
            self.next += 1
            self.own[cmid][sent["userid"]] = {"id": sent.get("id") or str(self.next), "values": differs}
        return done


@pytest.fixture(scope="module")
def parse():
    from playwright.sync_api import sync_playwright

    from musai.automation._loop import ensure_subprocess_capable_loop

    ensure_subprocess_capable_loop()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser.new_page().evaluate
        browser.close()


@pytest.fixture
def moodle(parse):
    fake = Moodle(parse)
    return fake, content_moodle.ContentMoodle(fake, fake.origin, 9, "k")


ANA = Student(id=1, full_name="Ana Sofía López García", matricula="363001")
JUAN = Student(id=2, full_name="Juan Pérez Ruiz", matricula="363002")
TAREA = {"id": "7", "module": "assign", "name": "Tarea 3", "visible": True}
QUIZ = {"id": "8", "module": "quiz", "name": "Quiz 2", "visible": False}


def rows(site, answer, activity=TAREA, students=(ANA,), now=NOW):
    return chat.plan(site, answer, list(students), [activity], now=now, when=str)


def save(site, row):
    overrides.write(site, row["module"], row["cmid"], row["user"], before=chat._unwire(row["before"], row["module"]),
                    after=None if row["remove"] else chat._unwire(row["after"], row["module"]))


def test_two_more_days_then_one_more_then_back_to_the_group(moodle):
    fake, site = moodle
    [row] = rows(site, {"extra_days": 2})
    assert fake.posts == [] and (row["user"], row["remove"]) == ("11", False)
    # The last day Moodle accepts it is still after the new due date, so it stays.
    assert row["after"] == {"opens": "2027-03-01T00:00", "closes": "2027-03-09T23:55", "cutoff": "2027-03-09T23:55"}
    save(site, row)
    assert fake.own["7"]["11"]["values"] == {"duedate": datetime(2027, 3, 9, 23, 55)} and "12" not in fake.own["7"]

    [row] = rows(site, {"extra_days": 1})  # counted from what Ana has now; the last day follows, with its margin
    assert (row["before"]["closes"], row["after"]["closes"], row["after"]["cutoff"]) == ("2027-03-09T23:55", "2027-03-10T23:55", "2027-03-10T23:55")
    save(site, row)
    assert len(fake.own["7"]) == 1 and fake.own["7"]["11"]["id"] == "261" and fake.posts[-1]["id"] == "261"

    [row] = rows(site, {"remove": True})
    assert row["remove"] and row["after"]["closes"] == "2027-03-07T23:55"
    save(site, row)
    assert fake.own["7"] == {}
    with pytest.raises(chat.Question, match="already has the group's dates"):
        rows(site, {"remove": True})


def test_the_groups_own_day_takes_the_override_away_instead_of_being_refused(moodle):
    fake, site = moodle
    save(site, rows(site, {"extra_days": 2})[0])
    [row] = rows(site, {"closes": "2027-03-07"})  # a day without a time keeps the usual time
    assert row["after"]["closes"] == "2027-03-07T23:55" and row["remove"]
    save(site, row)
    assert fake.own["7"] == {}


def test_a_quiz_attempt_time_and_day_for_two_students(moodle):
    fake, site = moodle
    late = datetime(2027, 3, 10)
    with pytest.raises(chat.Question, match="would still be closed"):
        rows(site, {"extra_attempts": 1}, QUIZ, now=late)
    found = rows(site, {"extra_attempts": 1, "closes": "2027-03-12T18:00", "extra_minutes": 30}, QUIZ, (ANA, JUAN), late)
    assert [row["user"] for row in found] == ["11", "12"]
    assert found[0]["after"] == {"opens": "2027-03-01T00:00", "closes": "2027-03-12T18:00", "limit": 90.0, "attempts": 2}
    for row in found:
        save(site, row)
    assert fake.own["8"]["12"]["values"] == {"timeclose": datetime(2027, 3, 12, 18), "timelimit": 90.0, "attempts": "2"}
    # A student with an override isn't in the quiz's list any more: the table names them.
    assert rows(site, {"attempts": 4}, QUIZ, (ANA,), late)[0]["before"]["attempts"] == 2


def test_nothing_is_written_over_a_change_made_meanwhile_and_every_write_is_read_back(moodle):
    fake, site = moodle
    [row] = rows(site, {"extra_days": 2})
    save(site, row)
    with pytest.raises(MoodleSourceError, match="changed in Moodle"):
        save(site, row)
    sent = len(fake.posts)
    fake.keep = False
    [again] = rows(site, {"extra_days": 1})
    with pytest.raises(MoodleSourceError, match="did not keep"):
        save(site, again)
    assert len(fake.posts) == sent + 1
    [back] = rows(site, {"remove": True})
    fake.own["7"] = {}
    with pytest.raises(MoodleSourceError, match="changed in Moodle"):
        save(site, back)


def test_a_student_moodle_does_not_name_is_never_guessed(moodle):
    fake, site = moodle
    with pytest.raises(chat.Question, match="doesn't list"):
        rows(site, {"extra_days": 1}, students=(Student(id=3, full_name="Juan Pérez Ruiz", matricula="999999"),))
    fake.people = {key: text.split(",")[0] for key, text in fake.people.items()}  # a Moodle that hides the emails
    assert rows(site, {"extra_days": 1}, students=(JUAN,))[0]["user"] == "12"


HAS = {"opens": OPENS, "closes": CLOSES, "cutoff": None}
TEST = {"opens": OPENS, "closes": CLOSES, "limit": 60, "attempts": 1}


@pytest.mark.parametrize("module, now_has, answer, says", [
    ("assign", HAS, {"extra_attempts": 1}, chat.NO_ATTEMPTS), ("assign", HAS, {"extra_minutes": 30}, chat.NO_LIMIT),
    ("assign", {**HAS, "closes": None}, {"extra_days": 2}, chat.NO_CLOSE), ("assign", HAS, {"closes": "2027-03-04"}, chat.PASSED),
    ("assign", HAS, {"opens": "2027-03-09"}, chat.ORDER), ("quiz", {**TEST, "attempts": 0}, {"extra_attempts": 1}, chat.UNLIMITED),
    ("quiz", {**TEST, "limit": None}, {"extra_minutes": 30}, chat.NO_LIMIT), ("quiz", TEST, {"attempts": 40}, chat.MOST_ATTEMPTS),
    ("assign", {**HAS, "closes": datetime(2027, 2, 1)}, {"extra_days": 3}, chat.STILL_CLOSED)])
def test_what_cannot_be_is_asked_back(module, now_has, answer, says):
    with pytest.raises(chat.Question) as asked:
        chat.after(module, now_has, answer, now=NOW, say={"student": "Ana", "activity": "X"}, when=str)
    assert asked.value.template == says


def test_a_day_without_a_time_and_an_assignment_with_only_a_last_day():
    def after(now_has, answer):
        return chat.after("assign", now_has, answer, now=NOW, say={"student": "Ana", "activity": "X"}, when=str)

    midnight = {**HAS, "closes": datetime(2027, 3, 8)}
    assert after(midnight, {"closes": "2027-03-12"})["closes"] == datetime(2027, 3, 12, 23, 55)  # not the first minute of that day
    only_last = {"opens": None, "closes": None, "cutoff": CLOSES}
    assert after(only_last, {"extra_hours": 24}) == {"opens": None, "closes": None, "cutoff": CLOSES + timedelta(days=1)}
    grace = {**HAS, "cutoff": CLOSES + timedelta(days=2)}
    assert after(grace, {"extra_days": 7})["cutoff"] == CLOSES + timedelta(days=9)
    assert after(HAS, {"extra_days": "7", "closes": "soon", "attempts": -1}) == HAS  # nothing readable, nothing changed


# ── in the chat ──────────────────────────────────────────────────────────────

@pytest.fixture
def asked(weighted_course, monkeypatch):  # noqa: F811
    client, course_id, _period, _activities, _token = weighted_course
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        course.moodle_server = "virtual3"
        people = [Student(full_name=name, matricula=str(number + course_id)) for name, number in
                  (("Ana Sofía López García", 795215000), ("Ana María Ruiz Soto", 796215000))]
        sess.add_all(people)
        sess.flush()
        sess.add_all(Enrollment(course_id=course_id, student_id=student.id) for student in people)
        sess.commit()
    soon = (datetime.now() + timedelta(days=3)).replace(hour=23, minute=55, second=0, microsecond=0)
    held = {"group": {"opens": soon - timedelta(days=7), "closes": soon, "cutoff": None}, "own": {}, "writes": [], "fail": ""}
    state = {"kinds": ["student_dates"], "sent": [], "held": held, "client": client, "course": course_id, "people": people, "soon": soon}

    def generate(**kwargs):
        name = kwargs["profile"].name
        if name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": state["kinds"][0]}), calls=1)
        state["sent"].append((name, json.loads(kwargs["contents"])))
        return gemini.AiResult(ok=True, text=json.dumps(state["next"][name]), calls=1)

    def read(_site, module, cmid, find):
        named = {str(100 + s.id): f"{s.full_name}, a{s.matricula}@uach.mx" for s in people}
        return {"group": held["group"], "students": {key: user and {
            "user": user, "override": "5" if user in held["own"] else None, "values": held["own"].get(user, held["group"])}
            for key, user in find(named).items()}}

    def write(_site, module, cmid, user, *, before, after):
        if held["fail"] and held["fail"] == user:
            raise MoodleSourceError(overrides.UNVERIFIED)
        held["writes"].append((module, cmid, user, after))
        held["own"][user] = after

    @contextmanager
    def connect(idc, _identity, *, host):
        assert (idc, host) == (581, "virtual3.uach.mx")
        yield object()

    snapshot = {"sections": [{"id": "1", "name": "Unidad 1", "number": 1, "visible": True}], "activities": [
        {"id": "7", "module": "assign", "name": "Tarea 3", "section": "1", "visible": True},
        {"id": "8", "module": "forum", "name": "Foro 1", "section": "1", "visible": True}]}
    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    monkeypatch.setattr(routes_content, "_contents", lambda professor, course: (snapshot, 0))
    monkeypatch.setattr(content_moodle, "connect", connect)
    monkeypatch.setattr(overrides, "read", read)
    monkeypatch.setattr(overrides, "write", write)
    monkeypatch.setattr("musai.automation.credentials.resolve_for_professor", lambda professor, **_: object())
    return state


def ask(state, answer, prompt="Dale a Ana López dos días más en la tarea 3"):
    state["next"] = answer if "course_dates" in answer else {chat.PROFILE.name: answer}
    with Session(engine) as sess:
        state["csrf"] = routes_content._csrf(sess.get(Course, state["course"]).professor_id, state["course"])
    sent = state["client"].post(f"/courses/{state['course']}/content-assistant/propose", data={"csrf": state["csrf"], "prompt": prompt})
    assert sent.status_code == 200, sent.text[:300]
    return wait(OWNER)


def approve(state, job):
    page = state["client"].post(f"/courses/{state['course']}/content-assistant/{job['id']}/student-dates/apply",
                                data={"csrf": state["csrf"]}, headers={"HX-Request": "true"})
    assert page.status_code == 200, page.text[:300]
    return page.text


def test_a_card_that_writes_only_on_approve_and_leaves_its_line_in_history(asked):
    ana = asked["people"][0]
    job = ask(asked, {"students": ["Ana López"], "activities": ["7"], "extra_days": 2, "tell": True})
    card, text = job["result"]["student_dates"], job["result"]["answer"]["text"]
    assert asked["held"]["writes"] == [] and "Tarea 3" in text and ana.full_name in text and "MUS+AI doesn't message anyone" in text
    assert chat.TELL in text and card["rows"][0]["after"]["closes"] == (asked["soon"] + timedelta(days=2)).isoformat(timespec="minutes")
    # Gemini sees the assignments and quizzes, never the group's list.
    name, sent = asked["sent"][-1]
    assert [item["name"] for item in sent["activities"]] == ["Tarea 3"] and "García" not in json.dumps(sent, ensure_ascii=False)

    page = asked["client"].get(f"/courses/{asked['course']}/content-assistant/{job['id']}").text
    assert "data-student-dates-apply" in page
    approve(asked, job)
    run = wait(OWNER, kind=chat.KIND)
    assert run["result"]["saved"] == 1
    assert asked["held"]["writes"] == [("assign", "7", str(100 + ana.id), {**asked["held"]["group"], "closes": asked["soon"] + timedelta(days=2)})]
    receipt = asked["client"].get(f"/courses/{asked['course']}/content-assistant/{job['id']}/student-dates/status").text
    assert 'data-student-dates-result="done"' in receipt and "/mod/assign/overrides.php?cmid=7" in receipt
    approve(asked, job)  # pressed twice: the same receipt, nothing written again
    assert len(asked["held"]["writes"]) == 1
    with Session(engine) as sess:
        course = sess.get(Course, asked["course"])
        logged = [row for row in sess.exec(select(AuditLog).where(AuditLog.target == f"course:{course.id}")) if row.action.startswith("student_dates")]
        assert [row.action for row in logged] == ["student_dates_started", "student_dates_written"] and not any(row.dry_run for row in logged)
        assert "Changed the dates of “Tarea 3” for 1 student" in [event.text() for event in course_history.events(sess, course, 7)]


def test_one_student_that_fails_does_not_stop_the_other_and_is_named(asked):
    first, second = asked["people"]
    job = ask(asked, {"students": ["Ana López", "Ana Ruiz"], "activities": ["7"], "extra_days": 1}, "Un día más para Ana López y Ana Ruiz en la tarea 3")
    asked["held"]["fail"] = str(100 + first.id)
    approve(asked, job)
    run = wait(OWNER, kind=chat.KIND, status="failed")
    assert (run["result"]["saved"], [item["student"] for item in run["result"]["failures"]]) == (1, [first.full_name])
    receipt = asked["client"].get(f"/courses/{asked['course']}/content-assistant/{job['id']}/student-dates/status").text
    assert 'data-student-dates-result="failed"' in receipt and first.full_name in receipt and "1 of 2" in receipt


@pytest.mark.parametrize("answer, says", [
    ({"students": [], "activities": ["7"], "extra_days": 2}, chat.WHO),
    ({"students": ["Beatriz"], "activities": ["7"], "extra_days": 2}, chat.WHO),  # a name nobody typed
    ({"students": ["Ana"], "activities": ["7"], "extra_days": 2}, "More than one student matches"),
    ({"students": ["Ana López"], "activities": [], "extra_days": 2}, chat.WHICH),
    ({"students": ["Ana López"], "activities": ["8"], "extra_days": 2}, chat.WHICH),  # a forum has no dates of its own
    ({"students": ["Ana López"], "activities": ["7"], "message": "¿Hasta cuándo?"}, "¿Hasta cuándo?"),
    ({"students": ["Ana López"], "activities": ["7"]}, chat.WHAT)])
def test_a_missing_piece_is_asked_and_moodle_is_not_opened(asked, answer, says):
    job = ask(asked, answer, "Dale a Ana / Ana López dos días más en la tarea 3")
    assert says in job["result"]["answer"]["text"] and "student_dates" not in job["result"]


def test_a_changed_card_is_refused(asked):
    job = ask(asked, {"students": ["Ana López"], "activities": ["7"], "extra_days": 2})
    card = job["result"]["student_dates"]
    card["rows"][0]["after"]["closes"] = "2030-01-01T00:00"
    jobs.update(job["id"], result={"student_dates": card})
    assert "no longer available" in approve(asked, job) and asked["held"]["writes"] == []


def test_the_groups_date_change_and_one_students_reach_the_right_planner(asked, monkeypatch):
    seen = []
    monkeypatch.setattr(course_dates, "propose", lambda **options: seen.append(options["prompt"]) or (
        {"some_students": True} if "Ana" in options["prompt"] else {"ok": True, "answer": {"text": "group", "sources": [], "tools": []},
                                                                     "proposal": {"message": "", "actions": [], "notes": [], "memo": ""}}))
    asked["kinds"] = ["dates"]
    job = ask(asked, {"students": ["Ana López"], "activities": ["7"], "extra_days": 2})
    assert job["result"]["student_dates"]["rows"] and len(seen) == 1
    asked["kinds"] = ["student_dates"]
    job = ask(asked, {"students": [], "activities": ["7"], "extra_days": 2, "everyone": True}, "Dales dos días más a todos en la tarea 3 a los del grupo")
    assert job["result"]["answer"]["text"] == "group" and len(seen) == 2


def test_the_card_warns_when_mus_ai_grades_the_activity_before_that_student_finishes(asked):
    from musai.models import Activity, Partial

    with Session(engine) as sess:
        course = sess.get(Course, asked["course"])
        activity = Activity(course_id=course.id, name="Tarea 3", category="homework", moodle_cmid=7)
        period = sess.exec(select(Partial).where(Partial.course_id == course.id)).first()
        sess.add(activity)
        sess.flush()
        sess.add(ScheduledGradingRun(course_id=course.id, partial_id=period.id, professor_id=course.professor_id, phase="regular",
                                     due_at=asked["soon"] + timedelta(hours=8), original_deadline=asked["soon"], scope={"activities": [[activity.id]]}))
        sess.commit()
    job = ask(asked, {"students": ["Ana López"], "activities": ["7"], "extra_days": 2})
    assert "MUS+AI grades “Tarea 3” on its own on" in job["result"]["answer"]["text"]


@pytest.mark.parametrize("prompt", ["Dale otro intento a Juan en el quiz 2", "Give Ana 30 more minutes on the quiz", "Quita la extensión de Ana"])
def test_these_requests_reach_the_router(prompt):
    assert course_reader.needs_router(prompt)


@pytest.mark.parametrize("prompt, kind", [
    ("Can you grade just María's homework 4?", "grading"), ("Revisa la tarea 2 de Ana", "grading"), ("dale 3 días más a la tarea 3", "dates"),
    ("Dale dos días más a Ana para que le califique la tarea 2", "student_dates"), ("Give Ana another attempt before I grade", "student_dates"),
    ("¿Quién tiene prórroga en la tarea 3?", "question")])
def test_grading_some_students_and_the_groups_days_are_not_one_students_dates(monkeypatch, prompt, kind):
    monkeypatch.setattr(gemini, "generate", lambda **_: gemini.AiResult(ok=True, text='{"kind": "student_dates"}', calls=1))
    assert REAL_ROUTE(prompt)[0] == kind
