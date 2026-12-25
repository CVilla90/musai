"""What works best in a course is MUS+AI's default, and the professor's own words always win (the owner, December 25, 2026)."""
import json

import pytest

from musai.coursebuild import content_agent, content_lesson, content_moodle, practice, syllabus
from tests.test_bulk_removal import _course

QUESTION = {"type": "truefalse", "text": "Water boils at 100 °C at sea level.", "choices": [], "correct": None, "truth": True, "pairs": []}
QUIZ = {"kind": "quiz", "name": "Quiz 1", "section": "Week 1", "questions": [QUESTION]}
EXAM = {**QUIZ, "name": "Examen parcial 1", "attempts": 2, "limit_minutes": 45, "closes": "2027-02-28T23:59"}


def plan(*actions, **more):
    return content_agent.validated(json.dumps({"message": "Ready", "actions": list(actions)}), _course(), hidden=True, **more)


# ── When the right answers show ───────────────────────────────────────────────────

def test_a_quiz_with_limited_attempts_keeps_its_answers_until_it_closes():
    assert plan(EXAM).actions[0].show_answers == "closed" and plan({**QUIZ, "attempts": 1, "closes": "2027-02-28T23:59"}).actions[0].show_answers == "closed"


@pytest.mark.parametrize("quiz", [QUIZ, {**QUIZ, "attempts": 0, "closes": "2027-02-28T23:59"}, {**QUIZ, "attempts": 3}])
def test_practice_and_quizzes_without_a_date_keep_moodles_own_rule(quiz):
    assert plan(quiz).actions[0].show_answers is None


@pytest.mark.parametrize("asked", practice.ANSWERS)
def test_the_professors_choice_wins(asked):
    assert plan({**EXAM, "show_answers": asked}).actions[0].show_answers == asked


def test_blank_or_misplaced_answers_are_dropped():
    assert plan({**QUIZ, "show_answers": ""}).actions[0].show_answers is None
    assert plan({"kind": "label", "name": "Hi", "section": "Week 1", "description": "Hello.", "show_answers": "now"}).actions[0].show_answers is None


def test_moodles_checkboxes_for_each_choice():
    every = {field + moment for field in practice._TELLS for moment in practice._MOMENTS}
    closed = practice.answer_fields("closed", every)
    assert {name for name, on in closed.items() if on == "1"} == {field + "closed" for field in practice._TELLS} and set(closed) == every
    assert set(practice.answer_fields("now", every).values()) == {"1"} and set(practice.answer_fields("never", every).values()) == {"0"}
    assert practice.answer_fields("closed", {"rightanswerclosed"}) == {"rightanswerclosed": "1"} and practice.answer_fields(None, every) == {}


def test_an_existing_quiz_can_change_only_when_its_answers_show():
    action = content_agent.Action(kind="edit_quiz", target="quiz:31", show_answers="closed")
    assert action.settings_only()
    form = {"controls": {field + moment: None for field in practice._TELLS for moment in practice._MOMENTS}, "data": {}}
    fields = content_moodle.timing_fields(form, action)
    assert fields["rightanswerimmediately"] == "0" and fields["rightanswerclosed"] == "1" and "attempts" not in fields and "timeclose[enabled]" not in fields
    with pytest.raises(Exception, match="when the answers show"):
        content_moodle.timing_fields({"controls": {}, "data": {}}, action)


# ── Advice, never an obstacle ─────────────────────────────────────────────────────

def test_an_exam_without_its_limits_gets_one_line_of_advice():
    assert plan({**QUIZ, "name": "Midterm exam"}).notes == [practice.EXAM_LIMITS] and plan(EXAM).notes == [] and plan(QUIZ).notes == []
    assert plan({**QUIZ, "show_answers": "closed"}).notes == [practice.ANSWERS_NEED_A_DATE]


@pytest.mark.parametrize(("name", "exam"), [
    ("Exam 1", True), ("Examen final", True), ("Primer parcial", True), ("Examen departamental", True), ("Midterm", True),
    ("Practice exam 1", False), ("Repaso para el examen", False), ("Guía del segundo parcial", False), ("Examen diagnóstico", False),
    ("Quiz 3", False), ("Example of a report", False), ("Partial derivatives", False)])
def test_which_quizzes_are_exams(name, exam):
    assert practice.is_exam(name) is exam


# ── What students read ────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("description", "title", "points"), [
    ("Write a report about the experiment and upload it here.", "Grading criteria · 100 points", "1 point<"),
    ("Escribe un reporte del experimento y súbelo aquí para tu grupo.", "Cómo se califica · 100 puntos", "1 punto<")])
def test_criteria_speak_the_language_of_the_task(description, title, points):
    action = content_agent.Action(kind="assignment", name="Report", section="Week 1", description=description, opens="2027-01-25T00:00",
                                  closes="2027-01-31T23:59", criteria=[{"criterion": "A", "points": 99}, {"criterion": "B", "points": 1}])
    html = content_lesson.render_description(action)
    assert title in html and points in html


def test_a_typed_answer_with_an_apostrophe_accepts_both_ways_to_write_it():
    assert practice.typed_answers(["don't", "do not"]) == ["don't", "don’t", "do not"] and practice.typed_answers(["it’s"]) == ["it’s", "it's"]
    question = content_agent.Question(type="shortanswer", text="Say no.", choices=["don't", "do not"])
    fields = content_moodle.question_fields(question, 1, True)
    assert [fields[f"answer[{n}]"] for n in range(3)] == ["don't", "don’t", "do not"] and {fields[f"fraction[{n}]"] for n in range(3)} == {"1.0"}


def test_every_prompt_that_writes_content_has_the_rules():
    branches = content_agent.activity_prompt(["glossary"])[0]
    assert all(practice.RULES in prompt for prompt in (content_agent.SYSTEM, branches, syllabus.AI_SYSTEM))
    assert len(practice.RULES.split()) < 190  # short: it travels with every content request


def test_a_date_can_be_left_blank_but_never_left_out():
    """Optional in the schema, Gemini said "it closes February 28" and left the date out of the quiz (3 runs in 7)."""
    items = content_agent.SCHEMA["properties"]["actions"]["items"]
    assert {"opens", "closes"} <= set(items["required"])
    assert {"opens", "closes"} <= set(content_agent.activity_prompt(["quiz"])[1]["properties"]["actions"]["items"]["required"])
    assert plan({"kind": "label", "name": "Hi", "section": "Week 1", "description": "Hello.", "opens": "", "closes": ""}).actions[0].closes is None


def test_attempts_on_homework_are_dropped_and_the_plan_stands():
    task = {"kind": "assignment", "name": "Report", "section": "Week 1", "description": "Write a report.", "opens": "2027-01-25T00:00",
            "closes": "2027-01-31T23:59", "criteria": [{"criterion": "Clear data", "points": 100}], "attempts": 1, "show_answers": "now"}
    assert plan(task).actions[0].attempts is None and plan(task).actions[0].closes.day == 31
