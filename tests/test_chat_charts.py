"""Charts under a chat answer, and a Gradebook nobody has read yet (the owner, December 23, 2026).

The chat said "there are no students enrolled" about a group whose Gradebook MUS+AI had never read. And every number
in a chart comes from the database: the model only picks which chart.
"""

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

from musai.assistant import charts, course_reader, tools
from musai.models import Activity, Course, Enrollment, Grade, Partial, PartialGrade, Professor, Semester, Student
from musai.web import charts as drawn
from musai.web.markdown import render_markdown

MARKS = [100, 90, 70, 60, 20]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Group A was read from Moodle: five students with one activity graded, and one with nothing. B never was."""
    engine = create_engine(f"sqlite:///{tmp_path / 'charts.db'}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(tools, "ro_engine", engine)
    with Session(engine) as sess:
        sess.add(Semester(id=1, name="2026-2", starts_on=date(2026, 7, 1), ends_on=date(2026, 12, 31)))
        sess.add(Professor(id=1, email="maestra@uach.mx", full_name="Maestra", access="approved"))
        for course_id, group in ((1, "1-LED-A"), (2, "1-LED-B")):
            sess.add(Course(id=course_id, professor_id=1, semester_id=1, subject="INGLES I", level=1, group_code=group,
                            moodle_course_id=str(900 + course_id), gradebook_ingested_at=datetime(2026, 12, 1) if course_id == 1 else None))
            for order, name in enumerate(("Parcial 1", "Parcial 2", "Examen Final Ordinario"), 1):
                sess.add(Partial(id=course_id * 10 + order, course_id=course_id, name=name, sega_evaluacion=str(order)))
        sess.add(Activity(id=1, course_id=1, partial_id=11, name="Tarea 1: My routine", category="general"))
        sess.add(Activity(id=2, course_id=1, partial_id=11, name="Examen 1", category="exam"))
        sess.add(Activity(id=3, course_id=1, partial_id=11, name="Proyecto", category="special"))
        for number, mark in enumerate([*MARKS, None], 1):
            sess.add(Student(id=number, matricula=f"30000{number}", full_name=f"Student {number}"))
            sess.add(Enrollment(student_id=number, course_id=1))
            if mark is not None:
                sess.add_all([Grade(student_id=number, activity_id=activity, value=mark, source="moodle_csv") for activity in (1, 2, 3)])
        sess.commit()
    yield engine
    engine.dispose()


def chart(kind, **asked):
    return tools._chart(1, kind, asked.pop("group", "1-LED-A"), lang=asked.pop("lang", "en"), **asked)


# ── a Gradebook that was never read ──────────────────────────────────────────

@pytest.mark.parametrize("ask", [
    lambda: tools._group_status(1, "1-LED-B"), lambda: tools._partial_trend(1, "1-LED-B"), lambda: tools._at_risk(1, "1-LED-B"),
    lambda: tools._group_activity_grades(1, "1-LED-B", "Parcial 1"), lambda: tools._student_status(1, "Nobody Known"),
    lambda: tools._student_activity_grades(1, "Nobody Known", "Parcial 1"), lambda: tools._compare_participation(1, "1-LED-B"),
    lambda: chart("passing", group="1-LED-B")[1]])
def test_never_read_is_not_told_as_no_students(world, ask):
    answer = ask()
    assert answer["gradebook_not_read"] == ["1-LED-B"] and "has not read this Gradebook" in answer["note"]
    assert "enrolled" not in answer


def test_a_group_read_and_really_empty_is_told_as_empty(world):
    with Session(world) as sess:
        course = sess.get(Course, 2)
        course.gradebook_ingested_at = datetime(2026, 12, 2)
        sess.add(course)
        sess.commit()
    assert tools._group_status(1, "1-LED-B")["enrolled"] == 0
    assert [group["students"] for group in tools._list_groups(1)] == [6, 0]


def test_the_list_of_groups_says_which_were_never_read(world):
    assert [group["students"] for group in tools._list_groups(1)] == [6, "not read from Moodle yet"]


def test_the_question_that_needed_it_is_collected(world):
    unread = set()
    asked = {tool.__name__: tool for tool in tools.tools_for(1, unread=unread)}
    asked["list_groups"]()
    asked["group_status"]("1-LED-A")
    assert not unread, "looking at the list is no reason to open Moodle"
    asked["group_status"]("1-LED-B")
    assert unread == {"1-LED-B"}


@pytest.mark.parametrize("read, expected", [
    ({"refreshed": 7, "now_enrolled": 32}, ["Leí", "32", "second"]),
    ({"answer": {"text": "The Gradebook refresh did not finish: no internet"}}, ["first", "no internet"])])
def test_the_chat_reads_it_and_asks_again(monkeypatch, read, expected):
    from musai.web import routes_content

    answers = iter([{"ok": True, "unread": True, "answer": {"text": "first", "sources": [], "tools": []}},
                    {"ok": True, "answer": {"text": "second", "sources": [], "tools": []}}])
    monkeypatch.setattr(course_reader, "answer", lambda **_: next(answers))
    monkeypatch.setattr(routes_content, "_gradebook_refresh", lambda *_: read)
    monkeypatch.setattr(routes_content, "trace", lambda *_, **__: None)
    text = routes_content._answer(1, SimpleNamespace(email="x"), SimpleNamespace(id=2), {"prompt": "¿Cuántos aprobaron?", "language": "es"}, [], [])["answer"]["text"]
    places = [text.index(part) for part in expected]
    assert places == sorted(places)


# ── the same grades as the Gradebook page ────────────────────────────────────

def test_a_partial_nobody_computed_has_its_estimates(world):
    status = tools._group_status(1, "1-LED-A", "Parcial 1")["partials"][0]
    assert (status["graded"], status["passing"], status["not_passing"], status["estimates"]) == (5, 3, 2, 5)
    assert [student["final"] for student in tools._at_risk(1, "1-LED-A")["students"]] == [2.0, 6.0]
    assert tools._student_status(1, "300001")["partials"][0]["final"] == 10


def test_a_saved_grade_with_no_activities_behind_it_still_counts(world):
    with Session(world) as sess:
        sess.add(PartialGrade(student_id=1, partial_id=12, value_0_10=8.4, sega_value=8.4))
        sess.commit()
    status = tools._group_status(1, "1-LED-A", "Parcial 2")["partials"][0]
    assert status["graded"] == 1 and "estimates" not in status


def test_weights_that_lower_every_grade_are_told(world):
    with Session(world) as sess:
        moved = sess.get(Activity, 3)
        moved.category = "general"
        sess.add(moved)
        sess.commit()
    assert "no activities" in tools._group_status(1, "1-LED-A", "Parcial 1")["partials"][0]["warning"][0]
    assert "no activities" in chart("passing")[1]["warning"][0]


# ── the charts ───────────────────────────────────────────────────────────────

def test_who_passed(world):
    spec, told = chart("passing")
    assert spec["labels"] == ["7 or more", "Below 7", "No grade yet"] and spec["datasets"][0]["data"] == [3, 2, 1]
    assert spec["center"] == "60%" and spec["headline"] == "3 of 5" and "Parcial 1" in spec["title"]
    assert told["numbers"] == {"7 or more": 3, "Below 7": 2, "No grade yet": 1} and told["estimates"] == 5


def test_the_professors_own_mark(world):
    spec, _ = chart("passing", minimum_percent=60)
    assert spec["labels"][0] == "60% or more" and spec["datasets"][0]["data"][0] == 4


def test_how_grades_are_spread(world):
    spec, _ = chart("distribution")
    assert spec["labels"] == ["0–4.9", "5–5.9", "6–6.9", "7–7.9", "8–8.9", "9–10"]
    assert spec["datasets"][0]["data"] == [1, 0, 1, 1, 0, 2] and spec["headline"] == "Average 6.8"
    assert spec["tones"] == ["two"] * 3 + ["one"] * 3
    one, _ = chart("distribution", activity="Tarea 1")
    assert one["labels"][0] == "0–49%" and one["datasets"][0]["data"] == [1, 0, 1, 1, 0, 2]


def test_a_mark_inside_a_band_colors_nothing(world):
    spec, _ = chart("distribution", minimum_percent=75)
    assert set(spec["tones"]) == {"one"} and not spec["legend"]


def test_averages_and_groups(world):
    assert chart("partials")[0]["datasets"][0]["data"] == [6.8]
    assert chart("activities")[0]["labels"] == ["Tarea 1: My routine", "Examen 1", "Proyecto"]
    spec, told = chart("groups")
    assert spec["labels"] == ["1-LED-A"] and spec["datasets"][0]["data"] == [60] and told["groups_left_out"] == ["1-LED-B"]


@pytest.mark.parametrize("asked", [
    {"kind": "radar"}, {"kind": "passing", "partial": "Parcial 2"}, {"kind": "groups", "partial": "Parcial 2"},
    {"kind": "passing", "partial": "Parcial 9"}, {"kind": "activities", "partial": "Parcial 2"},
    {"kind": "passing", "activity": "Tarea 9"}, {"kind": "passing", "group": "9-ZZZ-Z"}, {"kind": "passing", "minimum_percent": 700}])
def test_nothing_to_draw_is_said(world, asked):
    spec, told = chart(asked.pop("kind"), **asked)
    assert spec is None and told["error"]


def test_another_professor_gets_nothing(world):
    assert tools._chart(2, "passing", "1-LED-A")[0] is None and tools._chart(None, "passing", "1-LED-A")[0] is None


def test_an_answer_has_few_charts_and_never_the_same_twice(world):
    kept = []
    show = {tool.__name__: tool for tool in tools.tools_for(1, charts=kept, lang="es")}["show_chart"]
    show("passing", "1-LED-A"), show("passing", "1-LED-A"), show("distribution", "1-LED-A"), show("partials", "1-LED-A")
    assert len(kept) == charts.MOST and show("activities", "1-LED-A")["error"]
    assert kept[0]["labels"][0] == "7 o más"
    assert "show_chart" not in {tool.__name__ for tool in tools.tools_for(1)}, "a WhatsApp message has nowhere to put one"


# ── the drawing ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", tools.CHARTS)
def test_it_is_closed_and_has_every_number_in_a_table(world, kind):
    spec, _ = chart(kind)
    html = str(drawn.draw(spec))
    assert html.startswith('<details class="assistant-chart"><summary>') and " open" not in html.split(">")[0]
    for value in spec["datasets"][0]["data"]:
        assert f"<td>{value:g}" in html


def test_an_activity_name_never_becomes_html():
    html = str(drawn.draw(charts.activities("<b>x</b>", [("<img src=x onerror=alert(1)>", 50)], lang="en")))
    assert "<img" not in html and "<b>x</b>" not in html


def test_the_shares_of_the_circle_agree_with_its_center(world):
    html = str(drawn.draw(chart("passing")[0]))
    assert html.count("60%") == 3 and "40%" in html, "in the center, in the list and on the part itself"
    assert html.count("<circle") == 2 and "<strong>1</strong><small></small>" in html, "who has no grade is counted beside it"


def test_a_full_circle_has_no_gap():
    html = str(drawn.draw(charts.passing("A", [90, 80], 2, 70, percent=False, lang="en")))
    assert 'stroke-dasharray="100.00 100"' in html and "No grade yet" not in html


def test_the_chart_is_under_its_answer(world):
    from musai.web.app import templates

    html = templates.env.from_string('{% from "content_thread.html" import answer_body with context %}{{ answer_body(answer) }}').render(
        t=lambda text, **_: text, answer={"text": "Tres de cinco.", "sources": [], "charts": [chart("passing", lang="es")[0]]})
    assert html.index("Tres de cinco") < html.index("Ver gráfica")


def test_a_chart_kept_from_before_is_still_drawn():
    html = str(render_markdown('```chart\n{"type":"line","title":"P1 vs P2","labels":["P1","P2"],"datasets":'
                               '[{"label":"A","data":[7,8]},{"label":"B","data":[6,9]}]}\n```'))
    assert 'class="assistant-chart"' in html and html.count('class="chart-bar"') == 4 and "<td>8</td>" in html
