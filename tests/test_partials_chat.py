"""Partials through the Course Assistant chat (task 23, step 5A).

The chat proposes compute, curve, grades by hand and extra credit as a card with each grade before
and after; Approve saves it in MUS+AI through the partial page's own functions. Moodle and SEGA are
never touched.
"""
import json

import pytest
from sqlmodel import Session, select

from musai import jobs
from musai.ai import gemini
from musai.assistant import course_partials, course_reader
from musai.db import engine
from musai.models import Activity, Enrollment, Grade, PartialGrade, Student
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)

OWNER = "professor@uach.mx"


@pytest.fixture
def partials(weighted_course, monkeypatch):  # noqa: F811
    client, course_id, period, activities, _ = weighted_course
    base = f"/courses/{course_id}"
    assert client.post(base + "/mapping", data={f"partial_{a}": period for a in activities},
                       follow_redirects=False).status_code == 303
    with Session(engine, expire_on_commit=False) as sess:
        from musai.models import Course

        sess.get(Course, course_id).moodle_server = "virtual3"  # the chat needs a mapped Moodle course
        ana = Student(full_name="Ana Sofía López García", matricula=str(694215000 + course_id))
        sess.add(ana)
        sess.flush()
        sess.add(Enrollment(course_id=course_id, student_id=ana.id))
        for activity, value in zip(activities, (60, 50, 40, 70)):
            sess.add(Grade(student_id=ana.id, activity_id=activity, value=value))
        sess.commit()
    answers = {}

    def generate(**kwargs):
        name = kwargs["profile"].name
        if name == "course_router":
            return gemini.AiResult(ok=True, text='{"kind": "partials"}', calls=1)
        assert name == "partials_chat"
        sent = json.loads(kwargs["contents"])
        answers["sent"] = sent
        return gemini.AiResult(ok=True, text=json.dumps(answers["next"]), calls=1)

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    return client, course_id, period, ana, answers


def _ask(client, course_id, prompt, answers, answer):
    answers["next"] = answer
    sent = client.post(f"/courses/{course_id}/content-assistant/propose",
                       data={"csrf": routes_content._csrf(_professor_id(course_id), course_id), "prompt": prompt})
    assert sent.status_code == 200, (sent.status_code, sent.text[:300])
    return wait(OWNER)


def _professor_id(course_id):
    from musai.models import Course

    with Session(engine) as sess:
        return sess.get(Course, course_id).professor_id


def _approve(client, course_id, job_id):
    return client.post(f"/courses/{course_id}/content-assistant/{job_id}/partials/apply",
                       data={"csrf": routes_content._csrf(_professor_id(course_id), course_id)},
                       headers={"HX-Request": "true"})


def _saved(period, student_id):
    with Session(engine) as sess:
        return sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period,
                                                    PartialGrade.student_id == student_id)).first()


def test_partial_requests_reach_the_router():
    for prompt in ("Compute Partial 1", "Aplica la curva al parcial 2", "Add 0.5 extra credit to Ana"):
        assert course_reader.needs_router(prompt), prompt


def test_compute_is_proposed_and_saved_only_on_approve(partials):
    client, course_id, period, ana, answers = partials
    job = _ask(client, course_id, "Compute Partial 1", answers, {"intent": "compute", "period": str(period)})
    result = job["result"]
    assert result["route"] == "partials" and answers["sent"]["periods"] == [{"id": str(period), "name": "Partial 1"}]
    assert "Ana" not in json.dumps(answers["sent"])  # period names and ids only, no roster
    card = result["partials"]
    assert card["intent"] == "compute" and card["count"] == 2 and card["changed"] == 2 and card["approval"]
    assert "**Partial 1** · recompute the exact grades from the Gradebook." in result["answer"]["text"]
    assert "2 students; 2 exact grades change." in result["answer"]["text"]
    assert _saved(period, ana.id) is None  # nothing saved by the proposal
    page = client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert "data-partials-apply" in page

    done = _approve(client, course_id, job["id"])
    assert done.status_code == 200 and "data-partials-saved" in done.text
    assert _saved(period, ana.id).value_0_10 is not None
    after = jobs.get(job["id"], owner=OWNER)["result"]
    assert after["partials"]["saved"] and after["proposal"]["memo"].startswith("Partial changes saved:")
    again = _approve(client, course_id, job["id"])
    assert "data-partials-refused" in again.text  # one card, one save


def test_a_grade_by_hand_needs_saved_grades_first_and_refuses_a_changed_row(partials):
    client, course_id, period, ana, answers = partials
    by_hand = {"intent": "override", "period": str(period),
               "changes": [{"student": "Ana López", "value": "8,5", "reason": "Oral exam"}]}
    first = _ask(client, course_id, "Ponle 8.5 a Ana en el parcial 1", answers, by_hand)
    assert "Recompute Partial 1 first" in first["result"]["answer"]["text"] and not first["result"].get("partials")

    assert client.post(f"/courses/{course_id}/partial/{period}/compute", follow_redirects=False).status_code == 303
    job = _ask(client, course_id, "Ponle 8.5 a Ana en el parcial 1", answers, by_hand)
    change = job["result"]["partials"]["changes"][0]
    assert change["student_id"] == ana.id and change["value"] == 8.5 and change["after"] == 8.5
    assert f"- Ana Sofía López García: {change['before']:.1f} → **8.5** (Oral exam)" in job["result"]["answer"]["text"]

    # The page changes Ana's grade before the professor approves: the card no longer matches.
    assert client.post(f"/courses/{course_id}/partial/{period}/extra", data={"student_id": ana.id, "extra": "1"},
                       follow_redirects=False).status_code == 303
    refused = _approve(client, course_id, job["id"])
    assert "data-partials-refused" in refused.text and _saved(period, ana.id).curve_mode != "manual"


def test_extra_credit_is_saved_with_its_reason(partials):
    client, course_id, period, ana, answers = partials
    assert client.post(f"/courses/{course_id}/partial/{period}/compute", follow_redirects=False).status_code == 303
    job = _ask(client, course_id, "Add 0.5 extra credit to Ana in Partial 1", answers,
               {"intent": "extra", "period": str(period),
                "changes": [{"student": str(694215000 + course_id), "value": "0.5", "reason": "Cultural event"}]})
    change = job["result"]["partials"]["changes"][0]
    assert change["after"] == round(change["before"] + 0.5, 1)
    assert "data-partials-saved" in _approve(client, course_id, job["id"]).text
    saved = _saved(period, ana.id)
    assert saved.extra_points == 0.5 and saved.extra_note == "Cultural event"


def test_a_tampered_card_is_refused(partials):
    client, course_id, period, ana, answers = partials
    assert client.post(f"/courses/{course_id}/partial/{period}/compute", follow_redirects=False).status_code == 303
    job = _ask(client, course_id, "Ana 9", answers, {"intent": "override", "period": str(period),
                                                    "changes": [{"student": "Ana", "value": "9"}]})
    card = job["result"]["partials"]
    jobs.update(job["id"], result={"partials": {**card, "changes": [{**card["changes"][0], "value": 10.0}]}})
    assert "data-partials-refused" in _approve(client, course_id, job["id"]).text
    assert _saved(period, ana.id).curve_mode != "manual"


@pytest.mark.parametrize("answer, said", [
    ({"intent": "override", "changes": [{"student": "Ana", "value": "85"}]}, "Partial grades go from 0 to 10."),
    ({"intent": "extra", "changes": [{"student": "Nobody Here", "value": "1"}]}, "No student in this group matches"),
    ({"intent": "unclear", "message": "Which period?"}, "Which period?"),
    ({"intent": "clear_curve"}, "Nothing would change in Partial 1."),
])
def test_unclear_requests_ask_and_propose_nothing(partials, answer, said):
    client, course_id, period, ana, answers = partials
    assert client.post(f"/courses/{course_id}/partial/{period}/compute", follow_redirects=False).status_code == 303
    job = _ask(client, course_id, "something about the partial", answers, {"period": str(period), **answer})
    assert said in job["result"]["answer"]["text"] and not job["result"].get("partials")


def test_the_curve_lists_each_grade_that_changes(partials):
    client, course_id, period, ana, answers = partials
    job = _ask(client, course_id, "Apply the curve to Partial 1", answers, {"intent": "curve", "period": str(period)})
    card = job["result"]["partials"]
    assert card["changes"] and all(c["after"] >= c["before"] for c in card["changes"])
    assert "data-partials-saved" in _approve(client, course_id, job["id"]).text
    assert _saved(period, ana.id).curve_mode == "auto"


def test_the_page_and_the_chat_share_one_set_of_functions():
    from musai.web import routes_partial

    for name in ("compute", "curve_auto", "curve_clear", "override", "extra_credit"):
        assert callable(getattr(routes_partial, name))
    assert Activity  # (imported for the fixture's mapping)


def _row(course_id, period, student_id):
    from musai.models import Course, Partial
    from musai.web import routes_partial

    with Session(engine, expire_on_commit=False) as sess:
        rows = routes_partial._compute_for_course(sess, sess.get(Course, course_id), sess.get(Partial, period))
    return next(row for row in rows if row["student"].id == student_id)


def _page(client, course_id, period, path, **form):
    assert client.post(f"/courses/{course_id}/partial/{period}/{path}", data=form,
                       follow_redirects=False).headers["location"] == f"/courses/{course_id}/partial/{period}"


def test_a_group_change_approved_late_never_undoes_a_newer_grade(partials):
    """Codex, December 19: clear_curve approved after the page set a new grade by hand cleared it."""
    client, course_id, period, ana, answers = partials
    _page(client, course_id, period, "compute")
    _page(client, course_id, period, "override", student_id=ana.id, final="8.5")
    job = _ask(client, course_id, "Quita la curva del parcial 1", answers, {"intent": "clear_curve", "period": str(period)})
    assert job["result"]["partials"]["changes"]
    _page(client, course_id, period, "override", student_id=ana.id, final="9.5")
    assert "data-partials-refused" in _approve(client, course_id, job["id"]).text
    saved = _saved(period, ana.id)
    assert saved.curve_mode == "manual" and saved.final_value_0_10 == 9.5


@pytest.mark.parametrize("path, form", [("extra", {"extra": "0.2"}), ("compute", {})])
def test_any_change_to_the_period_refuses_an_older_card(partials, path, form):
    client, course_id, period, ana, answers = partials
    _page(client, course_id, period, "compute")
    job = _ask(client, course_id, "Apply the curve to Partial 1", answers, {"intent": "curve", "period": str(period)})
    if path == "compute":  # a new mark in the Gradebook, picked up by a recompute on the page
        with Session(engine) as sess:
            grade = sess.exec(select(Grade).where(Grade.student_id == ana.id)).first()
            grade.value = 100
            sess.commit()
        _page(client, course_id, period, "compute")
    else:
        _page(client, course_id, period, path, student_id=ana.id, **form)
    assert "data-partials-refused" in _approve(client, course_id, job["id"]).text
    assert _saved(period, ana.id).curve_mode != "auto"


def test_a_preview_past_the_cap_shows_what_will_be_saved(partials):
    """Codex, December 19: a manual 9.5 plus 1 extra shows 10; removing the extra previewed 9.0, saved 9.5."""
    client, course_id, period, ana, answers = partials
    _page(client, course_id, period, "compute")
    _page(client, course_id, period, "override", student_id=ana.id, final="9.5")
    _page(client, course_id, period, "extra", student_id=ana.id, extra="1")
    assert _row(course_id, period, ana.id)["final_10"] == 10.0
    job = _ask(client, course_id, "Quita el punto extra de Ana", answers,
               {"intent": "extra", "period": str(period), "changes": [{"student": "Ana", "value": "0"}]})
    change = job["result"]["partials"]["changes"][0]
    assert (change["before"], change["after"]) == (10.0, 9.5)
    assert "data-partials-saved" in _approve(client, course_id, job["id"]).text
    assert _row(course_id, period, ana.id)["final_10"] == 9.5


@pytest.mark.parametrize("answer", [
    {"intent": "curve"},
    {"intent": "override", "changes": [{"student": "Ana", "value": "9.8"}]},
    {"intent": "override", "changes": [{"student": "Ana", "value": ""}]},
    {"intent": "extra", "changes": [{"student": "Ana", "value": "2"}]},
])
def test_every_preview_equals_the_saved_grade(partials, answer):
    client, course_id, period, ana, answers = partials
    _page(client, course_id, period, "compute")
    _page(client, course_id, period, "extra", student_id=ana.id, extra="0.7")
    _page(client, course_id, period, "override", student_id=ana.id, final="9.1")
    job = _ask(client, course_id, "a partial change", answers, {"period": str(period), **answer})
    changes = job["result"]["partials"]["changes"]
    assert "data-partials-saved" in _approve(client, course_id, job["id"]).text
    for change in changes:
        assert _row(course_id, period, change["student_id"])["final_10"] == change["after"], change
