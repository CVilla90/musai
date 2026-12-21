"""Task 23 step 7B: category weights through the Course Assistant chat.

"Make homework worth 30%", "los exámenes valen 40% en todos los parciales", "add a Projects category worth
20%": Gemini sees the regular periods with their percentages and the category names, never students. The
card shows each share before and after and how many computed grades would go out of date; Approve saves it
in MUS+AI as the Weights page does.
"""
import json

import pytest
from sqlmodel import Session, select

from musai import jobs
from musai.ai import gemini
from musai.assistant import course_reader, course_weights
from musai.db import engine
from musai.models import AuditLog, Course, CourseGradeWeights, Enrollment, Grade, Partial, Student
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)

OWNER = "professor@uach.mx"


@pytest.fixture
def weights_chat(weighted_course, monkeypatch):  # noqa: F811
    client, course_id, period, activities, token = weighted_course
    assert client.post(f"/courses/{course_id}/mapping", data={f"partial_{a}": period for a in activities},
                       follow_redirects=False).status_code == 303
    with Session(engine, expire_on_commit=False) as sess:
        sess.get(Course, course_id).moodle_server = "virtual3"  # the chat needs a mapped Moodle course
        ana = Student(full_name="Ana Sofía López García", matricula=str(794215000 + course_id))
        sess.add(ana)
        sess.flush()
        sess.add(Enrollment(course_id=course_id, student_id=ana.id))
        for activity, value in zip(activities, (60, 50, 40, 70)):
            sess.add(Grade(student_id=ana.id, activity_id=activity, value=value))
        sess.add(Partial(course_id=course_id, name="Extraordinario", sega_evaluacion="EXTRAORDINARIO"))
        sess.commit()
    answers = {}

    def generate(**kwargs):
        name = kwargs["profile"].name
        if name == "course_router":
            return gemini.AiResult(ok=True, text='{"kind": "weights"}', calls=1)
        assert name == "weights_chat"
        answers["sent"] = json.loads(kwargs["contents"])
        answers["schema"] = kwargs["response_schema"]
        return gemini.AiResult(ok=True, text=json.dumps(answers["next"]), calls=1)

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    return client, course_id, period, token, answers


def _professor_id(course_id):
    with Session(engine) as sess:
        return sess.get(Course, course_id).professor_id


def _ask(client, course_id, answers, answer, prompt="Make exams worth 40%"):
    answers["next"] = answer
    sent = client.post(f"/courses/{course_id}/content-assistant/propose",
                       data={"csrf": routes_content._csrf(_professor_id(course_id), course_id), "prompt": prompt})
    assert sent.status_code == 200, (sent.status_code, sent.text[:300])
    return wait(OWNER)


def _approve(client, course_id, job_id):
    return client.post(f"/courses/{course_id}/content-assistant/{job_id}/weights/apply",
                       data={"csrf": routes_content._csrf(_professor_id(course_id), course_id)},
                       headers={"HX-Request": "true"})


def _setup(course_id):
    with Session(engine) as sess:
        return sess.get(CourseGradeWeights, course_id)


def _set(period, *changes):
    return {"intent": "set", "periods": [str(period)],
            "changes": [{"category": key, "percent": value} for key, value in changes]}


@pytest.mark.parametrize("prompt", ["Make homework worth 30%", "Pon los exámenes en 40 por ciento",
                                    "Set exams to 40%", "los exámenes valen 40% en el parcial 2",
                                    "Change the weight of forums to 10"])
def test_weight_requests_reach_the_router(prompt):
    assert course_reader.needs_router(prompt)


def test_weights_are_proposed_and_saved_only_on_approve(weights_chat):
    client, course_id, period, _, answers = weights_chat
    job = _ask(client, course_id, answers, _set(period, ("general", "40"), ("exam", "40")))
    result = job["result"]
    assert result["route"] == "weights"
    # Gemini sees the regular periods with their percentages and the categories, never students.
    assert answers["sent"]["periods"] == [{"id": str(period), "name": "Partial 1", "percent": {}}]
    assert {c["key"] for c in answers["sent"]["categories"]} >= {"general", "special", "exam", "forum"}
    assert "Ana" not in json.dumps(answers["sent"]) and "Extraordinario" not in json.dumps(answers["sent"])
    assert answers["schema"]["properties"]["periods"]["items"]["enum"] == [str(period)]
    text = result["answer"]["text"]
    assert "**Partial 1** · category weights." in text
    assert "- General: not set → **40%**" in text and "- Exam: not set → **40%**" in text and "Special" not in text
    assert "- Default, the rest: 100% → **20%**" in text
    assert "Saved in MUS+AI only when you approve" in text
    assert _setup(course_id) is None or str(period) not in _setup(course_id).periods  # nothing saved yet
    assert "data-weights-apply" in client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text

    done = _approve(client, course_id, job["id"])
    assert done.status_code == 200 and "data-weights-saved" in done.text
    assert _setup(course_id).periods[str(period)] == {"general": 4000, "exam": 4000}
    with Session(engine) as sess:
        audit = sess.exec(select(AuditLog).where(AuditLog.action == "grade_weights_saved")
                          .order_by(AuditLog.id.desc())).first()
    assert audit.actor == OWNER and not audit.dry_run and "course_assistant" in str(audit.detail_json)
    after = jobs.get(job["id"], owner=OWNER)["result"]
    assert after["weights"]["saved"] and after["proposal"]["memo"].startswith("Weight changes saved:")
    assert "data-weights-refused" in _approve(client, course_id, job["id"]).text  # one card, one save


def test_a_new_category_and_the_share_left_for_default(weights_chat):
    client, course_id, period, token, answers = weights_chat
    assert client.post(f"/courses/{course_id}/weights", data={"period": str(period), "csrf": token, "weight_general": "60",
                                                              "weight_exam": "20"}).status_code in (200, 303)
    job = _ask(client, course_id, answers, {"intent": "set", "periods": [str(period)], "changes": [
        {"category": "general", "percent": ""}, {"category": "new", "name": " Projects ", "percent": "12.5"}]},
        prompt="Remove the general percentage and add a Projects category worth 12.5%")
    text = job["result"]["answer"]["text"]
    assert "- General: 60% → **not set**" in text and "- Projects (new): **12.5%**" in text
    assert "- Default, the rest: 20% → **67.5%**" in text
    assert "data-weights-saved" in _approve(client, course_id, job["id"]).text
    setup = _setup(course_id)
    (key, name), = [(k, n) for k, n in setup.categories.items() if n == "Projects"]
    assert setup.periods[str(period)] == {"exam": 2000, key: 1250}


def test_computed_grades_that_would_go_out_of_date_are_counted(weights_chat):
    client, course_id, period, _, answers = weights_chat
    assert client.post(f"/courses/{course_id}/partial/{period}/compute", follow_redirects=False).status_code == 303
    job = _ask(client, course_id, answers, _set(period, ("general", "40"), ("exam", "40")))
    assert ("1 computed grade in Partial 1 would be out of date until you recompute it" in job["result"]["answer"]["text"]
            or "computed grades in Partial 1 would be out of date" in job["result"]["answer"]["text"])
    assert job["result"]["weights"]["periods"][0]["stale"] >= 1


def test_grades_computed_after_the_card_are_counted_again_at_approval(weights_chat):
    """Codex's review of 7B: the card said nothing would go out of date; grades computed before Approve change that."""
    client, course_id, period, _, answers = weights_chat
    job = _ask(client, course_id, answers, _set(period, ("general", "40"), ("exam", "40")))
    assert job["result"]["weights"]["periods"][0]["stale"] == 0
    assert client.post(f"/courses/{course_id}/partial/{period}/compute", follow_redirects=False).status_code == 303
    refused = _approve(client, course_id, job["id"])
    assert "data-weights-refused" in refused.text and "Computed grades changed since this proposal" in refused.text
    assert str(period) not in (_setup(course_id).periods if _setup(course_id) else {})
    # A fresh card counts them, and that one saves.
    fresh = _ask(client, course_id, answers, _set(period, ("general", "40"), ("exam", "40")))
    assert fresh["result"]["weights"]["periods"][0]["stale"] >= 1
    assert "data-weights-saved" in _approve(client, course_id, fresh["id"]).text


@pytest.mark.parametrize("answer, said", [
    ({"intent": "set", "periods": ["{period}"], "changes": [{"category": "general", "percent": "70"},
                                                            {"category": "exam", "percent": "40"}]},
     "would add up to 110%: more than 100%"),
    ({"intent": "set", "periods": ["{period}"], "changes": [{"category": "exam", "percent": "forty"}]},
     "percentage from 0 to 100"),
    ({"intent": "set", "periods": ["{period}"], "changes": [{"category": "exam", "percent": "20.555"}]},
     "percentage from 0 to 100"),
    ({"intent": "set", "periods": ["{period}"], "changes": [{"category": "new", "name": "Default", "percent": "5"}]},
     "Name the new category"),
    ({"intent": "set", "periods": ["{period}"], "changes": [{"category": "exam", "percent": ""}]},
     "already set"),
    ({"intent": "unclear", "message": "Which partial?"}, "Which partial?"),
    ({"intent": "set", "periods": [], "changes": [{"category": "exam", "percent": "20"}]}, "Say which grading period"),
])
def test_wrong_or_unclear_requests_ask_and_propose_nothing(weights_chat, answer, said):
    client, course_id, period, _, answers = weights_chat
    answer = json.loads(json.dumps(answer).replace("{period}", str(period)))
    result = _ask(client, course_id, answers, answer)["result"]
    assert said in result["answer"]["text"] and not result.get("weights")


def test_a_tampered_or_outdated_card_is_refused(weights_chat):
    client, course_id, period, token, answers = weights_chat
    job = _ask(client, course_id, answers, _set(period, ("general", "40"), ("exam", "40")))
    card = job["result"]["weights"]
    jobs.update(job["id"], result={"weights": {**card, "periods": [{**card["periods"][0], "shares": {"exam": 10000}}]}})
    assert "data-weights-refused" in _approve(client, course_id, job["id"]).text
    assert _setup(course_id) is None or str(period) not in _setup(course_id).periods

    fresh = _ask(client, course_id, answers, _set(period, ("general", "40"), ("exam", "40")))
    # The Weights page saves other percentages before the professor approves the chat's card.
    assert client.post(f"/courses/{course_id}/weights", data={"period": str(period), "csrf": token,
                                                              "weight_exam": "30"}).status_code in (200, 303)
    refused = _approve(client, course_id, fresh["id"])
    assert "data-weights-refused" in refused.text and "weights changed since this proposal" in refused.text
    assert _setup(course_id).periods[str(period)] == {"exam": 3000}
