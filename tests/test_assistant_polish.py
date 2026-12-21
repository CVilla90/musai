"""December 15, 2026: the Course Assistant fixes after task 19.

Label layouts and multicolor labels, plain quizzes outside the test tab, approval after a hand
edit in Moodle, the introduction flag, and attachments that are deleted after a day.
"""

import json
import os
import time

import pytest

from musai.config import settings
from musai.coursebuild import attachments, content_agent, content_lesson
from tests.test_content_assistant import authoring_snapshot, pilot, wait  # noqa: F401  (pilot is a fixture)


def snapshot(**extra):
    return {**authoring_snapshot(), "introduction_authoring": True, **extra}


def validate(*actions, snap=None):
    return content_agent.validated(json.dumps({"message": "Ready", "actions": list(actions)}),
                                   snap or snapshot(), hidden=True)


LABEL = {"kind": "label", "name": "Unit 3", "section": "abc", "description": "Read the **guide**.\n\n- One\n- Two"}
BLANK_COLORS = {"background_color": "", "text_color": "", "accent_color": ""}


# ── Multicolor labels ────────────────────────────────────────────────────────

def test_gemini_gradient_colors_fold_into_a_validated_gradient():
    action = validate({**LABEL, **BLANK_COLORS, "background_color": "FFDE59", "accent_color": "#f57",
                       "gradient_colors": ["#FF5757", "8C52FF", "", "#38B6FF", "#000000", "#FFFFFF"]}).actions[0]
    assert action.description_style == {"background": "#FFDE59", "accent": "#ff5577"}
    assert action.description_gradient == ["#FF5757", "#8C52FF", "#38B6FF", "#000000"]  # at most four
    plain = validate({**LABEL, **BLANK_COLORS, "gradient_colors": []}).actions[0]
    assert plain.description_gradient == [] and plain.description_style == {}
    # A tab carries no colors at all: dropped, never refused.
    tab = validate({"kind": "section", "name": "New tab", **BLANK_COLORS, "gradient_colors": ["#FF0000"]}).actions[0]
    assert not tab.description_gradient
    with pytest.raises(content_agent.InvalidProposal):
        validate({**LABEL, "description_gradient": ["red", "url(x)"]})


def test_schema_asks_for_gradient_colors_on_resources():
    resource = content_agent.SCHEMA["properties"]["actions"]["items"]
    assert "gradient_colors" in resource["required"]
    assert resource["properties"]["gradient_colors"] == {"type": "ARRAY", "items": {"type": "STRING"}}
    assert "gradient_colors" in content_agent.SYSTEM


def render(**fields):
    return content_lesson.render_description(content_agent.Action.model_validate({**LABEL, **fields}))


def test_a_readable_gradient_keeps_the_text_on_it():
    html = render(description_style={"background": "#FFDE59", "text": "#1F2937", "accent": "#FF5757"},
                  description_gradient=["#FFB4B4", "#B4E1FF"])
    assert "background-image:linear-gradient(135deg,#FFDE59,#FFB4B4,#B4E1FF)" in html
    assert "background-color:#FFDE59" in html  # the fallback where gradients are stripped
    assert "background-color:#FFFFFF" not in html  # no panel needed
    assert 'style="color:#1F2937"' in html


def test_a_vivid_gradient_picks_the_text_color_that_reads_on_every_stop():
    # White fails on the yellow; black reads at 4.5:1 or more on all four, so black it is.
    html = render(description_style={"background": "#FFDE59", "text": "#FFFFFF"},
                  description_gradient=["#FF5757", "#8C52FF", "#38B6FF"])
    assert "linear-gradient(135deg,#FFDE59,#FF5757,#8C52FF,#38B6FF)" in html
    assert "background-color:#FFFFFF" not in html and 'style="color:#000000"' in html


def test_a_gradient_no_color_reads_on_gets_a_white_panel_for_the_words():
    html = render(description_style={"background": "#FFDE59", "text": "#FFFFFF"},
                  description_gradient=["#1D4ED8", "#DB2777"])
    assert "linear-gradient(135deg,#FFDE59,#1D4ED8,#DB2777)" in html
    assert "background-color:#FFFFFF;border-radius:.75rem" in html
    # White text on a white panel would vanish: the words turn dark.
    assert ";color:#FFFFFF" not in html and '"color:#FFFFFF' not in html and 'style="color:#1F2937"' in html


@pytest.mark.parametrize(("ink", "stops", "expected"), [
    ("#1F2937", ["#FFDE59", "#FFFFFF"], "#1F2937"),
    (None, ["#000000", "#1D4ED8"], "#ffffff"),
    (None, ["#000000", "#FFFFFF"], None),
])
def test_readable_on_needs_four_and_a_half_to_one_on_every_stop(ink, stops, expected):
    assert content_lesson.readable_on(stops, ink) == expected
    if expected:
        assert all(content_lesson.contrast(expected, stop) >= 4.5 for stop in stops)


def test_a_solid_label_keeps_the_markup_it_always_had():
    html = render(description_style={"background": "#112233", "text": "#FFFFFF", "accent": "#EE9966"})
    assert "background:#112233" in html and "linear-gradient" not in html


def test_the_color_readback_also_compares_gradients():
    assert "node.style.backgroundImage" in content_lesson._MARKUP


# ── Label layouts ────────────────────────────────────────────────────────────

def test_label_layouts_render_differently():
    card, callout, banner = (render(description_layout=layout) for layout in ("card", "callout", "banner"))
    assert card == render()  # card is the default
    assert "border-left:6px solid #B45309" in callout and "<h3" in callout and "<h2" not in callout
    assert banner.count("<h2") == 1 and "background:#1D4ED8" not in banner
    accent = render(description_layout="banner", description_style={"accent": "#1D4ED8"})
    assert '<h2 style="margin:0;padding:.8rem 1.2rem;font-size:1.5rem;background:#1D4ED8;color:#ffffff;">' in accent
    assert len({card, callout, banner}) == 3


def test_layout_now_reaches_labels_and_still_drops_where_nothing_shows_it():
    assert validate({**LABEL, "description_layout": "banner"}).actions[0].description_layout == "banner"
    tab = validate({"kind": "section", "name": "New tab", "description_layout": "card"}).actions[0]
    assert tab.description_layout is None


def test_a_label_banner_with_a_gradient_and_a_picture():
    picture = {"url": "https://capacitacion.uach.mx/draftfile.php/1/user/draft/2/a.jpg", "alt": "Photo",
               "width": 300, "height": 400}
    action = content_agent.Action.model_validate({**LABEL, "image": True, "image_alt": "Photo",
                                                  "description_layout": "banner",
                                                  "description_style": {"background": "#FFF7ED", "accent": "#C2410C"},
                                                  "description_gradient": ["#DB2777", "#7C3AED"]})
    html = content_lesson.render_description(action, picture)
    assert html.count("<img") == 1 and 'alt="Photo"' in html
    assert "linear-gradient(135deg,#C2410C,#DB2777,#7C3AED)" in html  # the title strip
    assert "linear-gradient(135deg,#FFF7ED,#DB2777,#7C3AED)" in html  # the body


# ── Quizzes outside the Capacitación test tab ────────────────────────────────

QUIZ = {"kind": "quiz", "name": "Check", "section": "abc"}


def test_every_question_type_works_outside_the_test_tab():
    """The owner's pilot core (December 21, 2026): a professor's quiz mixes every type in any tab."""
    quiz = validate({**QUIZ, "questions": [
        {"type": "multichoice", "text": "Which is a greeting?", "choices": ["Hello", "Chair"], "correct": 0},
        {"type": "truefalse", "text": "Hello is a greeting.", "truth": True},
        {"type": "essay", "text": "Write a short introduction."},
        {"type": "ddwtos", "text": "I [[1]] from Chihuahua and she [[2]] from Juárez.", "choices": ["am", "is", "are"]},
    ]}, snap=snapshot(pilot=False)).actions[0]
    assert [q.type for q in quiz.questions] == ["multichoice", "truefalse", "essay", "ddwtos"]
    again = content_agent.validated(json.dumps({"message": "Ready", "actions": [quiz.model_dump(mode="json")]}),
                                    snapshot(pilot=False), hidden=True)
    assert again.actions[0].questions == quiz.questions


@pytest.mark.parametrize("question", [
    {"text": "No gaps here.", "choices": ["am"]},                          # a drag-and-drop text needs gaps
    {"text": "I [[2]] here.", "choices": ["am", "is"]},                    # gaps start at 1, in order
    {"text": "I [[1]] and [[1]].", "choices": ["am", "is"]},               # each gap once
    {"text": "I [[1]] and [[2]].", "choices": ["am"]},                     # a word for every gap
    {"text": "I [[1]].", "choices": ["am", "is", "are", "be", "was", "were"]},  # at most 4 extra words
    {"text": "I [[1]].", "choices": ["am", "AM"]},                         # distinct words
    {"text": "I [[1]].", "choices": ["am"], "correct": 0},                 # no other type's fields
])
def test_a_drag_and_drop_question_must_be_well_formed(question):
    with pytest.raises(ValueError):
        content_agent.Question(type="ddwtos", **question)


def test_the_test_tab_keeps_every_question_type():
    quiz = validate({**QUIZ, "questions": [{"type": "truefalse", "text": "Hello is a greeting.", "truth": True}]})
    assert quiz.actions[0].section_id == content_agent.PILOT_SECTION
    assert quiz.actions[0].questions[0].type == "truefalse"


# ── The first-tab tip ────────────────────────────────────────────────────────

def test_gemini_marks_an_introduction_the_keywords_would_miss():
    page = {"kind": "forum", "name": "Start here", "section": "Elsewhere", "description": "Course map and rules.",
            "introduction": True}
    assert validate(page).notes == [content_agent.FIRST_TAB_TIP]
    assert validate({**page, "introduction": False}).notes == []
    assert validate({**page, "section": "abc"}).notes == []  # already in the first tab
    # A tab cannot introduce anyone: the flag is dropped, not refused.
    assert not validate({"kind": "section", "name": "New tab", "introduction": True}).notes


# ── Approval after a hand edit in Moodle ─────────────────────────────────────

def test_new_items_still_go_ahead_after_a_hand_edit_elsewhere(pilot):
    client, _, (professor_id, course_id, _), writes, current = pilot
    url = f"/courses/{course_id}/content-assistant"
    data = {"csrf": __import__("musai.web.routes_content", fromlist=["_csrf"])._csrf(professor_id, course_id),
            "hidden": True}
    client.post(url + "/propose", data={**data, "prompt": "Create a new tab called abc"})
    draft = wait(settings.owner_email)
    # The professor adds a tab and a quiz by hand in Moodle before approving.
    current["sections"].append({"id": "77", "number": 4, "name": "By hand", "visible": True, "modules": ["78"]})
    current["quizzes"].append({"id": "78", "name": "Hand quiz", "section": "77"})
    client.post(f"{url}/{draft['id']}/review", data={**data, "decision": "approve"})
    result = wait(settings.owner_email)["result"]
    assert writes == [("section", "abc", True)]
    assert any(event["event"] == "course_changed_elsewhere" for event in result["events"])


def test_creations_only_qualify_and_course_settings_still_refuse():
    assert content_agent.creates_only({"actions": [{"kind": "section"}, {"kind": "quiz"}, {"kind": "label"}]})
    assert not content_agent.creates_only({"actions": [{"kind": "section", "first": True}]})
    assert not content_agent.creates_only({"actions": [{"kind": "label"}, {"kind": "hide"}]})
    assert not content_agent.creates_only({"actions": []})
    base = snapshot()
    hand_edit = {**base, "quizzes": [*base["quizzes"], {"id": "99", "name": "New", "section": "8901"}]}
    assert content_agent.settings_fingerprint(base) == content_agent.settings_fingerprint(hand_edit)
    assert content_agent.settings_fingerprint(base) != content_agent.settings_fingerprint({**base, "format": "topics"})


# ── Attachments are deleted a day after they arrive ──────────────────────────

def test_attachments_older_than_a_day_are_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "ROOT", tmp_path)
    old, fresh = tmp_path / "1" / "old.pdf", tmp_path / "2" / "fresh.pdf"
    for path in (old, fresh):
        path.parent.mkdir()
        path.write_bytes(b"%PDF")
    day_ago = time.time() - attachments.RETENTION.total_seconds() - 60
    os.utime(old, (day_ago, day_ago))
    assert attachments.sweep() == 1
    assert not old.exists() and not old.parent.exists()  # the empty folder goes too
    assert fresh.exists()
    assert attachments.sweep(now=time.time() + attachments.RETENTION.total_seconds() + 1) == 1
    assert not tmp_path.joinpath("2").exists()


def test_sending_the_same_file_again_restarts_its_clock(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "ROOT", tmp_path)
    path = tmp_path / "1" / "a.txt"
    path.parent.mkdir()
    attachments._store(path, b"one")
    day_ago = time.time() - attachments.RETENTION.total_seconds() - 60
    os.utime(path, (day_ago, day_ago))
    attachments._store(path, b"one")
    assert attachments.sweep() == 0 and path.read_bytes() == b"one"


def test_the_sweep_runs_at_most_every_ten_minutes(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(attachments, "sweep", lambda: calls.append(1))
    monkeypatch.setattr(attachments, "_last_sweep", None)
    attachments.sweep_now_and_then()
    attachments.sweep_now_and_then()
    assert calls == [1]
    monkeypatch.setattr(attachments, "_last_sweep", time.monotonic() - attachments._SWEEP_EVERY_S - 1)
    attachments.sweep_now_and_then()
    assert calls == [1, 1]


def test_a_saved_file_starts_the_sweep(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "ROOT", tmp_path)
    calls = []
    monkeypatch.setattr(attachments, "sweep_now_and_then", lambda: calls.append(1))
    attachments.save_document(1, "notes.txt", b"Hello class")
    assert calls == [1]


def test_a_page_on_a_dark_gradient_gets_text_that_reads_on_it():
    page = content_agent.Action.model_validate({**LABEL, "kind": "page", "description_gradient": ["#000000", "#1D4ED8"]})
    html = content_lesson.render_description(page)
    assert "linear-gradient(135deg,#000000,#1D4ED8)" in html
    assert 'style="color:#ffffff"' in html and "background-color:#FFFFFF" not in html
