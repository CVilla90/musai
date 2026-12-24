"""New content goes inside a tab, never above the tabs; an introduction is whatever the professor describes; and the text
at the top of a course can be cleared (the owner, December 24, 2026)."""
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from musai import transfer
from musai.ai import gemini
from musai.assistant import course_history, course_reader
from musai.config import settings
from musai.coursebuild import content_agent, content_lesson, content_moodle, publish_section
from musai.web import routes_content
from tests.test_bulk_removal import FakeMoodle, _course, _ids, no_wait  # noqa: F401  (fixture)
from tests.test_content_assistant import pilot, wait  # noqa: F401  (fixture)

LABEL = {"kind": "label", "name": "Welcome", "section": "Week 1", "description": "Hi, I'm Ana."}


def course(**changes):
    """Four sections; the general one shows above the tabs, as English I had it."""
    return {**_course(), "format": "onetopic", "section_zero_above_tabs": True, **changes}


def with_text(snapshot=None):
    snapshot = snapshot or course()
    snapshot["sections"][0]["text"] = True
    return snapshot


def plan(*actions, snapshot=None):
    return content_agent.validated(json.dumps({"message": "Ready", "actions": list(actions)}), snapshot or course(), hidden=True)


# ── Where new content goes ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("action", [
    {**LABEL, "section": "General"}, {**LABEL, "section": "section:9000"},
    {"kind": "move", "targets": ["activity:31"], "section": "section:9000"},
])
def test_nothing_new_goes_above_the_tabs(action):
    with pytest.raises(content_agent.InvalidProposal) as refused:
        plan(action)
    assert refused.value.issues[0]["type"] == "above_tabs" and str(refused.value) == content_agent.ABOVE_TABS


@pytest.mark.parametrize("snapshot", [
    course(section_zero_above_tabs=False),  # the general section is a tab itself
    course(format="topics"), course(format="weeks"),  # no tabs: the general section is the top of the content
])
def test_the_general_section_is_a_place_like_any_other_where_it_is_not_above_the_tabs(snapshot):
    assert plan({**LABEL, "section": "General"}, snapshot=snapshot).actions[0].section_id == "9000"
    assert not any("above_tabs" in tab for tab in json.loads(content_agent.context(
        snapshot, subject="English I", hidden=True, language="en", prompt="x"))["sections"])


def test_gemini_hears_which_section_is_above_the_tabs_and_whether_it_has_text():
    said = json.loads(content_agent.context(with_text(), subject="English I", hidden=True, language="en", prompt="x"))
    assert [tab.get("above_tabs", False) for tab in said["sections"]] == [True, False, False, False] and said["top_text"]
    assert not json.loads(content_agent.context(course(), subject="English I", hidden=True, language="en", prompt="x"))["top_text"]


def test_a_new_first_tab_is_created_and_then_moved():
    actions = plan({"kind": "section", "name": "Introduction", "first": True}, {**LABEL, "section": "Introduction"}).actions
    assert [action.kind for action in actions] == ["section", "label", "move_tab"]
    assert actions[2].before == "section:9001"
    empty = {**course(), "activities": [], "quizzes": [], "sections": course()["sections"][:1]}
    alone = plan({"kind": "section", "name": "Week 1"}, {"kind": "section", "name": "Introduction", "first": True},
                 {**LABEL, "section": "Introduction"}, snapshot=empty).actions
    assert [(action.kind, action.name) for action in alone] == [  # nothing to go in front of: it is created first
        ("section", "Introduction"), ("section", "Week 1"), ("label", "Welcome")]
    assert "coursedisplay" not in open(content_lesson.__file__, encoding="utf-8").read()


# ── Links ───────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("address, said, allowed", [
    ("https://chat.whatsapp.com/AbC123", "el grupo es https://chat.whatsapp.com/AbC123.", True),
    ("https://chat.whatsapp.com/AbC123", "use chat.whatsapp.com/AbC123 please", True),
    ("https://chat.whatsapp.com/AbC", "el grupo es https://chat.whatsapp.com/AbC123", False),  # cut short
    ("https://wa.me/526145550101", "mi WhatsApp es 614 555 0101", True),
    ("https://wa.me/526145550101", "mi WhatsApp es +52 614-555-0101", True),
    ("https://wa.me/14155550100", "my number is +1 415 555 0100", True),
    ("https://wa.me/526145550199", "mi WhatsApp es 614 555 0101", False),
    ("https://wa.me/52", "mi WhatsApp es 614 555 0101", False),
    ("https://wa.me/526145550101?text=Hola", "mi WhatsApp es 614 555 0101", False),
    ("https://example.com/help", "put a link to a page about greetings", False),
])
def test_only_the_professors_own_links(address, said, allowed):
    proposal = plan({**LABEL, "description": f"Write to me: [WhatsApp]({address})"})
    if allowed:
        return content_agent.check_links(proposal, said)
    with pytest.raises(content_agent.InvalidProposal) as refused:
        content_agent.check_links(proposal, said)
    assert str(refused.value) == content_agent.UNKNOWN_LINK


def test_a_link_reads_on_any_color_and_nothing_else_becomes_markup():
    action = content_agent.Action.model_validate({
        **LABEL, "description": "**Hi** [**My** WhatsApp](https://wa.me/526145550101)\n\n[x](https://a.example/?b=1&c=2)",
        "description_style": {"background": "#0B1220", "text": "#FFFFFF"}})
    html = content_lesson.render_description(action)
    assert html.count("<a href=") == 2 and 'href="https://wa.me/526145550101" target="_blank" rel="noopener noreferrer"' in html
    assert "background-color:#FFFFFF;color:#0B1220" in html and ">My WhatsApp</a>" in html
    assert 'href="https://a.example/?b=1&amp;c=2"' in html
    for text in ("[x](http://a.example)", "[x](javascript:alert(1))", "[x](https://a.example/'onclick=1)",
                 '[x](https://a.example/"onclick=1)', "[<b>x</b>](https:/a)", "\0" + "0\0"):
        assert "<a " not in content_lesson.plain_paragraphs(text) and "<b>" not in content_lesson.plain_paragraphs(text)


def test_moodle_must_keep_the_links():
    pages = iter([{"parts": ["Hi"], "links": ["https://wa.me/1"]}, {"parts": ["Hi"], "links": []}])
    site = SimpleNamespace(page=SimpleNamespace(evaluate=lambda *_: next(pages)))
    with pytest.raises(content_moodle.MoodleSourceError, match="links"):
        content_lesson.verify_description(site, "", "")


# ── The text at the top of the course ───────────────────────────────────────────────────────────────────────────────

def test_the_text_at_the_top_can_be_cleared_alone_or_with_everything():
    alone = plan({"kind": "remove", "target": "home"}, snapshot=with_text()).actions[0]
    assert (alone.kind, alone.target, [entry["type"] for entry in alone.affected]) == ("remove", "home", ["text"])
    everything = plan({"kind": "remove_many", "targets": ["course"]}, snapshot=with_text()).actions[0]
    assert [entry["type"] for entry in everything.affected].count("text") == 1
    assert plan({"kind": "remove_many", "targets": ["home"]}, snapshot=with_text()).actions[0].kind == "remove"
    for target in ({"kind": "remove", "target": "home"}, {"kind": "remove_many", "targets": ["home"]}):
        with pytest.raises(content_agent.ReviewError, match="no text at the top"):
            plan(target)


class TopText(FakeMoodle):
    """The section form of a Moodle whose general section has a text."""

    def __init__(self, *, keeps=False):
        super().__init__()
        self.course, self.text, self.keeps = with_text(), "<h2>Bienvenidos</h2>", keeps
        self.course["pilot"] = True

    def form(self, path, expected, **_):
        assert path == "/course/editsection.php?id=9000" and expected == {"id": "9000", "course": "162"}
        return {"data": {"name": "General", "summary_editor[text]": self.text}}

    def submit(self, path, form, changes, button, **_):
        assert (path, changes, button) == ("/course/editsection.php", {"summary_editor[text]": ""}, "submitbutton")
        self.calls.append(("clear",))
        if not self.keeps:
            self.text = ""


@pytest.fixture
def undo(tmp_path, monkeypatch):
    monkeypatch.setattr(publish_section, "BACKUP_DIR", tmp_path / "undo")
    return tmp_path / "undo"


def test_the_text_is_copied_cleared_and_read_back(undo):
    site = TopText()
    action = plan({"kind": "remove", "target": "home"}, snapshot=with_text()).actions[0]
    saved = site.remove(action)
    copies = list(undo.iterdir())
    assert saved["text"] and site.text == "" and [copy.name for copy in copies] == [saved["copy"]]
    assert copies[0].read_text(encoding="utf-8") == "<h2>Bienvenidos</h2>"
    with pytest.raises(content_moodle.MoodleSourceError, match="verify the removal"):
        TopText(keeps=True).remove(action)


def test_nothing_is_cleared_without_a_copy(monkeypatch):
    monkeypatch.setattr(publish_section, "keep_copy", lambda *_: None)
    site = TopText()
    with pytest.raises(content_moodle.MoodleSourceError, match="could not save a copy"):
        site.clear_text("9000")
    assert site.text and not site.calls


def test_the_chat_clears_everything_with_the_text(pilot, undo, no_wait, monkeypatch):  # noqa: F811
    client, _, (professor_id, course_id, _), _, _ = pilot
    site = TopText()
    site.snapshot = lambda: json.loads(json.dumps(site.course))
    monkeypatch.setattr(transfer, "run_backup", lambda professor, course, **_: {"ok": True, "file": "C:/backups/a.mbz"})

    @contextmanager
    def connect(*_, **__):
        yield site

    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.gemini, "generate", lambda **_: gemini.AiResult(ok=True, text=json.dumps(
        {"message": "Everything.", "actions": [{"kind": "remove_many", "targets": ["course"]}]})))
    base, csrf = f"/courses/{course_id}/content-assistant", routes_content._csrf(professor_id, course_id)
    client.post(base + "/propose", data={"csrf": csrf, "hidden": True, "prompt": "Borra todo el contenido del curso"})
    job = wait(settings.owner_email)
    url = f"{base}/{job['id']}"
    assert "The text at the top of the course" in client.get(url).text and site.text
    client.post(f"{url}/review", data={"csrf": csrf, "decision": "confirm_remove", "phrase": "DELETE FCCF_Eng_I", "safety": "yes"})
    job = wait(settings.owner_email)
    assert job["result"]["ok"] and job["result"]["completed"][0]["text"] and not site.text, job["result"]
    assert _ids(site.course["sections"]) == ["9000"] and "The text at the top of the course" in client.get(url).text


def test_the_chat_clears_only_the_text(pilot, undo, monkeypatch):  # noqa: F811
    client, _, (professor_id, course_id, _), _, _ = pilot
    site = TopText()
    site.snapshot = lambda: json.loads(json.dumps(site.course))

    @contextmanager
    def connect(*_, **__):
        yield site

    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.gemini, "generate", lambda **_: gemini.AiResult(ok=True, text=json.dumps(
        {"message": "The text.", "actions": [{"kind": "remove", "target": "home"}]})))
    base, csrf = f"/courses/{course_id}/content-assistant", routes_content._csrf(professor_id, course_id)
    client.post(base + "/propose", data={"csrf": csrf, "hidden": True, "prompt": "Quita el texto de arriba de las pestañas"})
    job = wait(settings.owner_email)
    url = f"{base}/{job['id']}"
    assert "MUS+AI keeps a copy of the text on this computer" in client.get(url).text and site.text
    for decision in ("approve", "confirm_remove"):  # one deletion keeps its two steps
        assert site.text
        client.post(f"{url}/review", data={"csrf": csrf, "decision": decision})
    job = wait(settings.owner_email)
    assert job["result"]["ok"] and not site.text and len(site.course["activities"]) == 5, job["result"]
    assert "The text at the top of the course" in client.get(url).text


@pytest.mark.parametrize("prompt", ["Create a home page with my WhatsApp", "Cambia la portada del curso a azul"])
def test_a_home_page_is_content_like_any_other(prompt, monkeypatch):
    """The router may still say "home" (its instructions did not change); it reaches the content chat."""
    monkeypatch.setattr(gemini, "generate", lambda **_: gemini.AiResult(ok=True, text='{"kind": "home"}'))
    assert course_reader.route(prompt)[0] == course_reader.CHANGE


@pytest.mark.parametrize("prompt, routed", [
    ("Create a label with my WhatsApp in Week 1", False), ("Pon este curso como maestría", True),
    ("Dale otro intento a Juan en el quiz 2", True), ("Crea un cuestionario que cierre el 15 de enero", False)])
def test_what_still_needs_the_router(prompt, routed):
    assert course_reader.needs_router(prompt) is routed


def test_the_history_tab_has_words_for_it():
    assert {"Cleared the text at the top of the course",
            "Deleted from Moodle: {n} activities, {tabs} tabs and the text at the top of the course"} <= set(course_history.WORDS)
