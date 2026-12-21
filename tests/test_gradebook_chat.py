"""The Gradebook in the Course Assistant chat (task 23 step 3, turn B).

Marks and activities outside Moodle as a card (Approve saves in MUS+AI only, the review page is a
second door), a Moodle refresh, the Excel link, students matched in code (no roster to Gemini),
and the out-of-10 question.
"""
import json
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from musai import jobs
from musai.ai import gemini
from musai.assistant import course_gradebook, course_reader
from musai.assistant.course_gradebook import Question
from musai.db import engine
from musai.models import Course, Grade, GradebookMark, GradebookProposal, Professor
from musai.web.app import app  # noqa: F401  (registers the routes before routes_course is imported)
from musai.web import activity_views, routes_content, routes_course
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE
from tests.test_gradebook_changes import gradebook  # noqa: F401  (fixture)

ROSTER = {
    "010420": SimpleNamespace(full_name="Ana Sofía López García"),
    "010421": SimpleNamespace(full_name="Ana López"),
    "010422": SimpleNamespace(full_name="Juan Pérez Ruiz"),
    "010423": SimpleNamespace(full_name="Juan Pablo Ruiz"),
}


@pytest.mark.parametrize("typed, matricula", [
    ("010422", "010422"),            # an ID
    ("Ana López", "010421"),         # a full name wins over a longer name that contains it
    ("ana sofia", "010420"),         # words of the name, any case, no accents
    ("Pérez", "010422"),
])
def test_students_are_matched_in_code(typed, matricula):
    assert course_gradebook.match_student(typed, ROSTER) == matricula


@pytest.mark.parametrize("typed, message", [
    ("Juan Ruiz", "More than one student"),
    ("Juan", "More than one student"),
    ("María", "No student in this group"),
    ("999999", "No student in this group"),
])
def test_an_unknown_or_ambiguous_student_gets_a_question(typed, message):
    with pytest.raises(Question) as raised:
        course_gradebook.match_student(typed, ROSTER)
    assert raised.value.template.startswith(message) and raised.value.params["name"] == typed


def _reading(**fields):
    return {"intent": "marks", "message": "", "activity_id": 0, "new_activity_name": "", "period": "",
            "category": "", "weight": "", "bonus": "", "marks": [], "everyone": "", **fields}


ACTIVITIES = {5: SimpleNamespace(id=5, name="Classwork", partial_id=7, category="default")}


@pytest.mark.parametrize("prompt, scale", [
    ("Ponle 9 de 10 a Juan", "10"), ("give Ana 9/10", "10"), ("Ana: 9 out of 10", "10"), ("9 sobre 10 a Ana", "10"),
    ("give Ana 85 out of 100", "100"), ("ponle 9 a Ana", "unsaid"), ("Give Ana 95 in Quiz 10", "unsaid"),
    ("pon 9.5 de 10.5", "unsaid"), ("Ponle 9 de 10.", "10"), ("Ana: 9/10, Juan: 8/10", "10"),
    # Codex, December 19: a percentage is a weight, not a mark's scale.
    ("Add a column outside Moodle called Lab, weight 20%, give Ana López 9", "unsaid"), ("Ana tiene 85%", "unsaid"),
    ("ponle 9 a Ana en el quiz de 10 preguntas", "unsaid"), ("Ana 9 de 10 y Juan 85 de 100", "unsaid"),
])
def test_the_scale_comes_from_the_professors_words(prompt, scale):
    """Live, December 19: Gemini read "ponle 9 a …" as out of 10. The scale is the code's call now."""
    assert course_gradebook.scale_in(prompt) == scale


def test_marks_out_of_ten_are_scaled_and_an_unsaid_scale_asks():
    raw = course_gradebook.raw_changes(_reading(activity_id=5, marks=[{"student": "Pérez", "value": "9.5"}]),
                                       activities=ACTIVITIES, roster=ROSTER, special={}, out_of="10")
    assert raw == {"items": [], "marks": [{"activity": 5, "matricula": "010422", "value": 95.0}]}
    with pytest.raises(Question) as raised:
        course_gradebook.raw_changes(_reading(activity_id=5, marks=[{"student": "Pérez", "value": "9"}]),
                                     activities=ACTIVITIES, roster=ROSTER, special={})
    assert raised.value.params == {"value": "9", "scaled": "90"}
    # 0 and anything above 10 read the same on both scales; "blank" clears.
    raw = course_gradebook.raw_changes(_reading(activity_id=5, marks=[{"student": "Pérez", "value": "0"},
                                                                     {"student": "Ana López", "value": "blank"}],
                                                everyone="85"),
                                       activities=ACTIVITIES, roster=ROSTER, special={})
    assert {m["matricula"]: m["value"] for m in raw["marks"]} == {"010420": 85.0, "010421": None, "010422": 0.0,
                                                                   "010423": 85.0}


def test_a_new_activity_outside_moodle_and_its_settings():
    raw = course_gradebook.raw_changes(_reading(new_activity_name=" Oral   participation ", period="7", weight="10"),
                                       activities=ACTIVITIES, roster=ROSTER, special={})
    assert raw["items"] == [{"ref": "new-activity", "name": "Oral participation", "period": "7",
                             "category": "default", "weight": "10"}]
    # Gemini naming an existing activity as new: the existing one is used.
    raw = course_gradebook.raw_changes(_reading(new_activity_name="classwork",
                                                marks=[{"student": "010421", "value": "70"}]),
                                       activities=ACTIVITIES, roster=ROSTER, special={})
    assert raw["marks"][0]["activity"] == 5 and raw["items"] == []
    with pytest.raises(Question, match="Which activity"):
        course_gradebook.raw_changes(_reading(activity_id=99), activities=ACTIVITIES, roster=ROSTER, special={})


@pytest.mark.parametrize("prompt", [
    "pon 90 a Ana en el evento cultural", "Update the gradebook from Moodle", "agrega una columna fuera de Moodle",
    "Pon 9/10 a Juan", "Set Ana's mark in Classwork to 80",
])
def test_gradebook_commands_reach_the_router(prompt):
    assert course_reader.needs_router(prompt)


def test_plain_content_commands_still_skip_the_router():
    assert not course_reader.needs_router("Add a quiz about the present perfect")


def _chat(monkeypatch, reading, *, kind="gradebook"):
    """The router answers `kind`; the Gradebook call answers `reading`. Returns what Gemini saw."""
    seen = {}

    def generate(**kwargs):
        if kwargs["profile"].name == "course_router":
            return gemini.AiResult(ok=True, text=json.dumps({"kind": kind}), calls=1)
        assert kwargs["profile"].name == "gradebook_chat"
        seen.update(json.loads(kwargs["contents"]))
        return gemini.AiResult(ok=True, text=json.dumps(_reading(**reading)), calls=1)

    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    return seen


def _setup(gradebook):  # noqa: F811
    client, professor_id, course_id, period_id, activity_id = gradebook
    with Session(engine) as sess:
        owner = sess.get(Professor, professor_id).email
    return client, owner, professor_id, course_id, period_id, activity_id


def _ask(client, owner, professor_id, course_id, prompt):
    client.post(f"/courses/{course_id}/content-assistant/propose", follow_redirects=False,
                data={"csrf": routes_content._csrf(professor_id, course_id), "prompt": prompt})
    return wait(owner)


def test_a_mark_is_proposed_in_the_chat_and_saved_only_after_approval(gradebook, monkeypatch):  # noqa: F811
    client, owner, professor_id, course_id, period_id, activity_id = _setup(gradebook)
    seen = _chat(monkeypatch, {"activity_id": activity_id, "out_of": "100",
                               "marks": [{"student": "Ada", "value": "95"}]})
    job = _ask(client, owner, professor_id, course_id, "Give Ada 95 in Classwork")
    result = job["result"]
    assert result["route"] == "gradebook" and result["gradebook"]["count"] == 1 and not result["gradebook"]["saved"]
    assert "**Ada Filter** · Classwork: 80 → 95" in result["answer"]["text"]
    assert "Ada" not in result["proposal"]["memo"] and "1 mark in Classwork" in result["proposal"]["memo"]
    # 🔴 No roster to Gemini: the request names Ada, the context names no student and no ID.
    context = json.dumps({key: value for key, value in seen.items() if key != "professor_request"})
    assert "Ada" not in context and "Grace" not in context and "01042" not in context
    assert [a["name"] for a in seen["activities"]] == ["Classwork"]
    with Session(engine) as sess:
        assert not sess.exec(select(GradebookMark).where(GradebookMark.activity_id == activity_id)).all()

    base = f"/courses/{course_id}/content-assistant/{job['id']}"
    card = client.get(base).text
    assert "data-gradebook-apply" in card and "data-answer-review" in card
    csrf = routes_content._csrf(professor_id, course_id)
    assert client.post(base + "/gradebook/apply", data={"csrf": "wrong"},
                       headers={"HX-Request": "true"}).status_code == 403
    saved = client.post(base + "/gradebook/apply", data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert saved.status_code == 200 and "data-gradebook-saved" in saved.text
    token = result["gradebook"]["token"]
    assert f'delete:a[data-answer-review][href$="/grades/review/{token}"]' in saved.text
    with Session(engine) as sess:
        mark = sess.exec(select(GradebookMark).where(GradebookMark.activity_id == activity_id)).one()
        assert (mark.value, mark.previous, mark.origin, mark.professor_id) == (95, 80, "assistant", professor_id)
        assert [g.value for g in sess.exec(select(Grade).where(Grade.activity_id == activity_id))] == [80, 80]
    after = client.get(base).text
    assert "data-gradebook-saved" in after and "data-gradebook-apply" not in after and "data-answer-review" not in after
    again = client.post(base + "/gradebook/apply", data={"csrf": csrf}, headers={"HX-Request": "true"})
    assert "data-gradebook-refused" in again.text and "already saved" in again.text
    assert client.get(f"/courses/{course_id}/grades/review/{token}").status_code == 404


def test_discarding_on_the_review_page_retires_the_card(gradebook, monkeypatch):  # noqa: F811
    client, owner, professor_id, course_id, period_id, activity_id = _setup(gradebook)
    _chat(monkeypatch, {"activity_id": activity_id, "marks": [{"student": "Grace", "value": "60"}]})
    job = _ask(client, owner, professor_id, course_id, "Grace tiene 60 en Classwork")
    review = job["result"]["answer"]["review_url"]
    csrf = activity_views.csrf(professor_id, course_id, "gradebook")
    assert client.post(review, data={"csrf": csrf, "discard": "true"}, follow_redirects=False).status_code == 303
    card = client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert "data-gradebook-declined" in card and "data-gradebook-apply" not in card and "data-answer-review" not in card
    memo = routes_content._job(owner, course_id, job["id"])["result"]["proposal"]["memo"]
    assert memo.startswith("Gradebook changes declined, nothing saved:")
    with Session(engine) as sess:
        assert not sess.exec(select(GradebookMark).where(GradebookMark.activity_id == activity_id)).all()


def test_a_mark_changed_since_the_proposal_is_refused(gradebook, monkeypatch):  # noqa: F811
    client, owner, professor_id, course_id, period_id, activity_id = _setup(gradebook)
    _chat(monkeypatch, {"activity_id": activity_id, "marks": [{"student": "Ada", "value": "95"}]})
    job = _ask(client, owner, professor_id, course_id, "Give Ada 95 in Classwork")
    marks = {"csrf": activity_views.csrf(professor_id, course_id, "gradebook"),
             "marks": [{"activity": activity_id, "matricula": "010420", "expected": [80, None], "value": 70}]}
    assert client.post(f"/courses/{course_id}/grades/marks", json=marks).json() == {"saved": 1}
    refused = client.post(f"/courses/{course_id}/content-assistant/{job['id']}/gradebook/apply",
                          data={"csrf": routes_content._csrf(professor_id, course_id)}, headers={"HX-Request": "true"})
    assert "data-gradebook-refused" in refused.text and "A mark changed" in refused.text
    with Session(engine) as sess:
        assert [m.value for m in sess.exec(select(GradebookMark).where(GradebookMark.activity_id == activity_id))] == [70]
        assert sess.get(GradebookProposal, job["result"]["gradebook"]["token"]) is not None


def test_an_unsaid_scale_or_an_unknown_student_asks_and_proposes_nothing(gradebook, monkeypatch):  # noqa: F811
    client, owner, professor_id, course_id, period_id, activity_id = _setup(gradebook)
    _chat(monkeypatch, {"activity_id": activity_id, "marks": [{"student": "Ada", "value": "9"}]})
    job = _ask(client, owner, professor_id, course_id, "ponle 9 a Ada en Classwork")
    assert "out of 100" in job["result"]["answer"]["text"] and "gradebook" not in job["result"]
    _chat(monkeypatch, {"activity_id": activity_id, "marks": [{"student": "Zoe", "value": "90"}]})
    job = _ask(client, owner, professor_id, course_id, "Give Zoe 90 in Classwork")
    assert "No student in this group matches “Zoe”" in job["result"]["answer"]["text"]
    with Session(engine) as sess:
        assert not sess.exec(select(GradebookProposal).where(GradebookProposal.course_id == course_id)).all()


def test_download_answers_with_the_excel_link(gradebook, monkeypatch):  # noqa: F811
    client, owner, professor_id, course_id, *_ = _setup(gradebook)
    _chat(monkeypatch, {"intent": "download"})
    job = _ask(client, owner, professor_id, course_id, "Download the gradebook in Excel")
    answer = job["result"]["answer"]
    assert answer["review_url"] == f"/courses/{course_id}/grades/download.xlsx" and not answer["applicable"]
    assert answer["review_label"] == "Download the Gradebook (Excel)"


def test_the_evidence_sheet_answers_with_its_own_link_and_it_opens(gradebook, monkeypatch):  # noqa: F811
    client, owner, professor_id, course_id, *_ = _setup(gradebook)
    _chat(monkeypatch, {"intent": "evidence"})
    answer = _ask(client, owner, professor_id, course_id, "Download the evidence sheet")["result"]["answer"]
    assert answer["review_url"] == f"/courses/{course_id}/export.xlsx" and "evidence sheet" in answer["text"]
    assert client.get(answer["review_url"]).content[:2] == b"PK"  # a real Excel file


def test_refresh_runs_the_gradebook_pages_own_moodle_read(gradebook, monkeypatch):  # noqa: F811
    client, owner, professor_id, course_id, *_ = _setup(gradebook)
    _chat(monkeypatch, {"intent": "refresh"})
    calls = []

    def read(job_id, professor, course):
        calls.append((professor, course))
        jobs.update(job_id, step="Signing in to Moodle…")
        return {"ok": True, "students_before": 2, "students_after": 3, "grades_new": 4, "grades_updated": 1}

    monkeypatch.setattr(routes_course, "_gradebook_work", read)
    client.post(f"/courses/{course_id}/content-assistant/propose", follow_redirects=False,
                data={"csrf": routes_content._csrf(professor_id, course_id), "prompt": "Refresh the gradebook"})
    import time
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        job = jobs.recent(owner=owner, kind=routes_content.KIND)[0]
        if job["status"] == "done":
            break
        time.sleep(0.05)
    assert calls == [(professor_id, course_id)]
    imported = jobs.recent(owner=owner, kind=routes_course.GRADEBOOK_IMPORT)[0]
    assert imported["status"] == "done" and job["result"]["refreshed"] == imported["id"]
    assert "2 → 3 students · 4 new and 1 updated grades" in job["result"]["answer"]["text"]
    assert "Signing in to Moodle…" in [step["msg"] for step in job["result"]["steps"]]
    assert job["result"]["answer"]["review_url"] == f"/courses/{course_id}/grades"


def test_a_catalog_only_course_is_told_up_front(monkeypatch):
    """Like the Gradebook page, which sends these courses to their grading workspace. No Gemini call."""
    monkeypatch.setattr(gemini, "generate", lambda **kwargs: pytest.fail("Gemini was called"))
    course = SimpleNamespace(catalog_only=True, id=1, moodle_env="prod", moodle_course_id=None)  # awaiting mapping
    result = course_gradebook.propose(professor=SimpleNamespace(email="p@uach.mx"), course=course,
                                      prompt="Download the gradebook", lang="es", conversation=[])
    assert result["answer"]["text"] == "El libro de calificaciones aún no está disponible para este curso."
    assert "gradebook" not in result and "review_url" not in result["answer"]


def test_only_the_explicit_gradebook_form_skips_gemini(gradebook, monkeypatch):  # noqa: F811
    """Live, December 19: "Add an activity outside Moodle called Oral participation to Parcial 2" went to
    the strict parser, which took the whole rest of the sentence as the name. It goes to Gemini now."""
    client, owner, professor_id, course_id, period_id, activity_id = _setup(gradebook)
    seen = _chat(monkeypatch, {"new_activity_name": "Oral participation", "period": str(period_id), "weight": "10"})
    job = _ask(client, owner, professor_id, course_id, "Add an activity outside Moodle called Oral participation to "
                                                       "Parcial 1, worth 10%")
    assert seen["professor_request"].startswith("Add an activity outside Moodle")
    assert "New activity outside Moodle: **Oral participation** · Parcial 1 · Default · weight 10%" in \
        job["result"]["answer"]["text"]


def test_a_mark_above_ten_cannot_be_out_of_ten():
    with pytest.raises(Question) as raised:
        course_gradebook.raw_changes(_reading(activity_id=5, marks=[{"student": "Pérez", "value": "95"}]),
                                     activities=ACTIVITIES, roster=ROSTER, special={}, out_of="10")
    assert raised.value.params == {"value": "95"}
