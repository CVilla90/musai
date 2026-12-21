import re
from io import BytesIO
from zipfile import ZipFile

import pymupdf
import pytest
from fastapi.testclient import TestClient

from musai.coursebuild import syllabus

MARKDOWN = """# Synthetic syllabus
## Week 1: Giving feedback
Objective: identify a useful suggestion.
Discuss examples in the forum.
## Week 2: Revising a paragraph
Objective: revise a paragraph using feedback.
Submit a short assignment.
"""

MINI_SYLLABUS = """# Giving useful feedback
## Topic 1: Notice before suggesting
Objective: distinguish a specific observation from a judgment.
### Quiz: Check the observation
Choose the statement that reports what a peer can see.
Question: Which statement is a specific observation?
A. The introduction has two examples.
B. The introduction is bad.
C. The author did not try.
Answer: A
### Forum: Talk about the example
Post one observation and explain what it helps your peer notice.
## Topic 2: Turn observations into actions
Objective: write a suggestion that names a concrete next step.
### Book: A short guide to revisions
Read the two examples before working on your draft.
Chapter: Be specific | Name the part of the draft you want the peer to revise.
Chapter: Suggest one change | Offer a small action and explain the benefit.
### Homework: Revise a paragraph
Submit the original paragraph, your revision, and one sentence explaining the change.
Criterion: Describe a specific change | 50
Criterion: Explain how the change helps | 50
## Topic 3: Check the revision
Objective: use an example to explain whether a revision helped.
### Forum: Share a before-and-after pair
Post your original sentence and revision, then reply to a classmate.
### Homework: Write a reflection
Submit a short reflection describing one improvement and one next step.
"""


@pytest.mark.parametrize("prompt,expected", [
    ("Build three topics using my syllabus", True),
    ("I have a syllabus. Can you plan three topics?", True),
    ("Crea 3 temas a partir de mi programa del curso", True),
    ("Create a quiz about the syllabus", False),
    ("Plan this course without a syllabus", False),
])
def test_assistant_detects_requests_for_a_syllabus(prompt, expected):
    assert syllabus.wants_syllabus(prompt) is expected


def test_extracts_pdf_docx_and_markdown():
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((40, 40), "Week 1: Giving feedback")
        assert "Giving feedback" in syllabus.extract("plan.pdf", pdf.tobytes())
    buffer = BytesIO()
    with ZipFile(buffer, "w") as docx:
        docx.writestr("word/document.xml",
                      '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                      '<w:body><w:p><w:r><w:t>Week 1: Giving feedback</w:t></w:r></w:p></w:body></w:document>')
    assert syllabus.extract("plan.docx", buffer.getvalue()) == "Week 1: Giving feedback"
    assert syllabus.extract("plan.md", MARKDOWN.encode()) == MARKDOWN.strip()
    with pytest.raises(syllabus.SyllabusError):
        syllabus.extract("fake.docx", b"not a Word document")


def test_local_plan_uses_the_syllabus_order_and_activity_types():
    plan = syllabus.draft(MARKDOWN, "Synthetic course", 2, "en")
    assert [task.kind for task in plan.sections[0].tasks] == ["page", "forum"]
    assert [task.kind for task in plan.sections[1].tasks] == ["page", "assignment"]
    assert len(syllabus.draft(MARKDOWN, "Synthetic course", 15, "en").sections) == 15


def test_syllabus_upload_defaults_to_local_and_requires_explicit_ai_opt_in(my_course, sign_in, monkeypatch):
    from musai.web import routes_syllabus
    from musai.web.app import app

    calls = []
    monkeypatch.setattr(routes_syllabus.jobs, "launch", lambda *args, **kwargs: calls.append(kwargs))
    client = sign_in(TestClient(app, follow_redirects=False))
    home = f"/courses/{my_course[1]}"
    page = client.get(home)
    assert page.status_code == 200
    assert 'type="file"' not in page.text and "Plan from a syllabus" not in page.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]

    def request_file():
        response = client.post(f"{home}/content-assistant/propose", data={
            "csrf": csrf, "prompt": "Use my syllabus to draft three topics with two activities each.",
        })
        assert response.status_code == 303
        waiting = client.get(response.headers["location"])
        assert 'name="file"' in waiting.text and "Attach your syllabus" in waiting.text
        assert waiting.template.name == "course_workspace.html"
        upload = next(form for form in re.findall(r"<form\b.*?</form>", waiting.text, re.S) if 'name="plan_id"' in form)
        return {"csrf": re.search(r'name="csrf" value="([^"]+)"', upload)[1],
                "plan_id": re.search(r'name="plan_id" value="([^"]+)"', upload)[1]}

    data = request_file()
    file = {"file": ("syllabus.md", MINI_SYLLABUS.encode(), "text/markdown")}
    response = client.post(home + "/syllabus", data=data, files=file)
    assert response.status_code == 303 and not calls
    preview = client.get(response.headers["location"])
    assert "Course build checklist" in preview.text
    assert preview.text.count("data-syllabus-topic>") == 3
    assert preview.text.count("data-syllabus-activity>") == 6
    assert "Which statement is a specific observation?" in preview.text
    assert "The introduction is bad." in preview.text
    assert "Correct answer" in preview.text
    assert "Offer a small action" in preview.text and "Explain how the change helps" in preview.text
    assert "reply to a classmate" in preview.text
    assert MINI_SYLLABUS.strip() not in preview.text
    replay = client.post(home + "/syllabus", data={**data, "send_to_gemini": "yes"}, files=file)
    assert replay.headers["location"] == response.headers["location"] and not calls
    upload = {**request_file(), "send_to_gemini": "yes"}
    response = client.post(home + "/syllabus", data=upload, files=file)
    assert response.status_code == 303
    assert calls[0]["params"]["target"] == my_course[1]
    assert calls[0]["params"]["weeks"] == 3 and calls[0]["params"]["mode"] == "gemini"
    client.post(home + "/syllabus", data=upload, files=file)
    assert len(calls) == 1


def test_long_pasted_syllabus_uses_local_intake_by_default(my_course, sign_in, monkeypatch):
    from musai.web import routes_syllabus
    from musai.web.app import app

    monkeypatch.setattr(routes_syllabus.jobs, "launch", lambda *args, **kwargs: pytest.fail("Gemini was not selected"))
    client = sign_in(TestClient(app, follow_redirects=False))
    home = f"/courses/{my_course[1]}"
    page = client.get(home)
    assert 'maxlength="48000"' in page.text
    csrf = page.context["csrf"]
    prompt = "Use this syllabus to draft three topics"
    source = MINI_SYLLABUS + "\n" + "Example syllabus notes with supplemental reading instructions. " * 390
    assert 24_000 < len(source) < syllabus.MAX_TEXT
    intake = client.post(f"{home}/content-assistant/propose", data={"csrf": csrf, "prompt": f"{prompt}\r\n\r\n{source}"})
    assert intake.status_code == 200
    assert intake.headers["cache-control"] == "private, no-store"
    assert intake.context["plan_job"]["params"]["prompt"] == prompt
    assert intake.context["syllabus_text"] == source.strip()
    assert re.search(r'name="source_kind" value="paste" checked', intake.text)
    assert 'name="send_to_gemini" value="yes" autocomplete="off"' in intake.text
    assert not re.search(r'name="send_to_gemini"[^>]+checked', intake.text)
    result = client.post(f"{home}/syllabus", data={
        "csrf": intake.context["syllabus_csrf"], "plan_id": intake.context["plan_job"]["id"],
        "source_kind": "paste", "syllabus_text": source,
    })
    assert result.status_code == 303
    saved = client.get(result.headers["location"])
    assert "Course build checklist" in saved.text
    assert saved.text.count("data-syllabus-topic>") == 3
    assert len(saved.context["plan_job"]["params"]["prompt"]) < 100
    assert client.post(f"{home}/content-assistant/propose", data={
        "csrf": csrf, "prompt": "x" * (syllabus.MAX_TEXT + 1),
    }).status_code == 422


def test_a_drag_and_drop_question_can_be_edited_in_the_draft():
    """Its words used to be missing from the form, so every save was refused."""
    import re

    from musai.coursebuild.content_agent import Question
    from musai.web.app import templates

    question = Question(type="ddwtos", text="I [[1]] here and she [[2]] there.", choices=["am", "is", "are"]).model_dump()
    page = templates.env.from_string(
        "{% import 'syllabus_edit.html' as edit with context %}{{ edit.questions([question], '/x', 'c', 1, 'a') }}"
    ).render(question=question, t=lambda text, **params: text.format(**params) if params else text)
    words = re.findall(r'<input name="choice" value="([^"]*)"', page)
    assert words == ["am", "is", "are"]
    assert Question(type="ddwtos", text=question["text"], choices=words).choices == words
