"""New words in a label that is already in the course (December 28, 2026): only what the professor asked for changes,
the card shows it before and after, and Moodle is read back."""
import json
import re

import pytest

from musai import i18n
from musai.ai import gemini
from musai.assistant import course_history
from musai.config import settings
from musai.coursebuild import content_agent, content_history, content_lesson, content_moodle, label_text, publish_section
from musai.coursebuild.content_agent import Action, InvalidProposal, ReviewError
from musai.coursebuild.content_lesson import render_description
from musai.coursebuild.label_text import Text, TextEdit
from musai.web import routes_content
from tests.test_content_assistant import pilot, wait  # noqa: F401  (fixture)
from tests.test_content_changes import FakeMoodle, _plan, _refused, chat  # noqa: F401  (fixture)

OURS = render_description(Action(kind="label", name="Welcome", section="Week 1", description=(
    "Hello, class. See the **guide** first.\n\n- Bring a pen\n- Bring paper\n\nZoom: [zoom.us/j/1](https://zoom.us/j/1)")))
#: Written by hand in Moodle: no paragraphs, line breaks, an entity, a picture.
THEIRS = 'Plain <b>text</b> here<br>line two<br>line three &amp; more<div><img src="a.png"> caption</div>'


def _edit(source, *edits):
    return label_text.plan(source, [TextEdit(**edit) for edit in edits])


def _set(n, text="", link=""):
    return {"op": "set", "n": n, "text": text, "link": link}


# ── The text, in pieces ─────────────────────────────────────────────────────────────────────────────────────────────

def test_a_label_is_read_as_numbered_pieces():
    rows = Text(OURS).for_prompt()
    assert [(row["n"], row["block"], row["in"], row["text"]) for row in rows] == [
        (1, 1, "heading", "Welcome"), (2, 2, "paragraph", "Hello, class. See the"), (3, 2, "paragraph", "guide"),
        (4, 2, "paragraph", "first."), (5, 3, "list item", "Bring a pen"), (6, 4, "list item", "Bring paper"),
        (7, 5, "paragraph", "Zoom:"), (8, 5, "paragraph", "zoom.us/j/1")]
    assert rows[7]["link"] == "https://zoom.us/j/1" and "link" not in rows[6]
    assert [row["text"] for row in Text(THEIRS).for_prompt()] == ["Plain", "text", "here", "line two", "line three & more", "caption"]
    file = '<p><a href="https://m/draftfile.php/5/user/draft/99/guia.pdf">Guía</a></p>'
    assert Text(file).for_prompt()[0]["link"] == "a file"  # its address changes every time the form opens


def test_badly_closed_html_is_read_and_scripts_are_left_alone():
    messy = '<p>one<p>two <i>x<ul><li>a<li>b<ul><li>c</ul></ul><!-- <p>c</p> --><script>var a="<p>no</p>"</script>tail'
    assert [row["text"] for row in Text(messy).for_prompt()] == ["one", "two", "x", "a", "b", "c", "tail"]
    new, _ = _edit(messy, _set(1, "ONE"), {"op": "remove", "n": 6})
    assert new == '<p>ONE<p>two <i>x<ul><li>a<li>b</ul><!-- <p>c</p> --><script>var a="<p>no</p>"</script>tail'


@pytest.mark.parametrize("source, why", [
    ('<p><img src="a.png"></p>', label_text.NO_TEXT), ("", label_text.NO_TEXT),
    ("<p>x</p>" * 201, label_text.TOO_LONG), (f"<p>{'x' * 12_001}</p>", label_text.TOO_LONG)])
def test_a_label_without_text_or_too_long_is_refused(source, why):
    with pytest.raises(ReviewError, match=re.escape(why)):
        Text(source)


# ── The edits ───────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("source, edits, old, new", [
    (OURS, [_set(1, "Hi & <b>welcome</b>")], ">Welcome<", ">Hi &amp; &lt;b&gt;welcome&lt;/b&gt;<"),  # escaped, never HTML
    (OURS, [_set(3, "workbook")], ">guide<", ">workbook<"),  # the bold stays, and the spaces around it
    (OURS, [_set(2, "Hi. See the")], "Hello, class. See the ", "Hi. See the "),
    (OURS, [{"op": "remove", "n": 6}], '<li style="color:#19372e">Bring paper</li>', ""),
    (OURS, [{"op": "remove", "n": 5}, {"op": "remove", "n": 6}],
     '<ul><li style="color:#19372e">Bring a pen</li><li style="color:#19372e">Bring paper</li></ul>', ""),
    (OURS, [{"op": "add", "n": 6, "text": "- Bring water"}], "Bring paper</li>",
     'Bring paper</li><li style="color:#19372e">Bring water</li>'),
    (OURS, [{"op": "add", "n": 4, "text": "New one"}], "first.</p>", 'first.</p><p style="color:#19372e">New one</p>'),
    # After a title: like the paragraphs, not another title.
    (OURS, [{"op": "add", "n": 1, "text": "New one"}], '<p style="color:#19372e">Hello',
     '<p style="color:#19372e">New one</p><p style="color:#19372e">Hello'),
    (OURS, [_set(8, "Class link")], ">zoom.us/j/1<", ">Class link<"),  # words over the same address
    (THEIRS, [{"op": "remove", "n": 4}], "<br>line two", ""),
    (THEIRS, [{"op": "add", "n": 3, "text": "New one"}], " here<br>", " here<br>New one<br>"),
    (THEIRS, [_set(5, "more & more")], "line three &amp; more", "more &amp; more"),
    (THEIRS, [{"op": "remove", "n": 6}], " caption", ""),  # the picture and its box stay
])
def test_an_edit_changes_its_words_and_nothing_else(source, edits, old, new):
    assert source.count(old) == 1
    assert _edit(source, *edits)[0] == source.replace(old, new)


@pytest.mark.parametrize("edit", [_set(8, "zoom.us/j/2"), _set(8, "zoom.us/j/1", "https://zoom.us/j/2")])
def test_words_that_are_an_address_change_with_it(edit):
    new, changes = _edit(OURS, edit)
    assert 'href="https://zoom.us/j/2"' in new and ">https://zoom.us/j/2<" in new or ">zoom.us/j/2<" in new
    assert "zoom.us/j/1" not in new
    assert changes[-1]["op"] == "link" and changes[-1]["before"] == "https://zoom.us/j/1" and changes[-1]["after"] == "https://zoom.us/j/2"


def test_an_added_paragraph_keeps_the_font_but_not_the_bold_the_link_or_the_id():
    source = '<p id="a" class="x"><span style="font-size:20px"><strong><a href="https://a.mx">Go</a></strong></span></p>'
    new, _ = _edit(source, {"op": "add", "n": 1, "text": "See **this** at [the site](https://a.mx/b)"})
    added = new.removeprefix(source)
    assert new.startswith(source) and added.startswith('<p class="x"><span style="font-size:20px">See <strong')
    assert ">this</strong>" in added and 'href="https://a.mx/b"' in added and added.endswith("</span></p>") and " id=" not in added


def test_what_changes_is_said_by_paragraph_as_people_read_it():
    _, changes = _edit(OURS, _set(3, "**workbook**"), {"op": "remove", "n": 5}, {"op": "add", "n": 1, "text": "New one"},
                       _set(8, "Here", "https://zoom.us/j/2"))
    assert changes == [
        {"op": "add", "in": "paragraph", "before": "", "after": "New one"},
        {"op": "set", "in": "paragraph", "before": "Hello, class. See the guide first.", "after": "Hello, class. See the workbook first."},
        {"op": "remove", "in": "list item", "before": "Bring a pen", "after": ""},
        {"op": "set", "in": "paragraph", "before": "Zoom: zoom.us/j/1", "after": "Zoom: Here"},
        {"op": "link", "in": "paragraph", "text": "Here", "before": "https://zoom.us/j/1", "after": "https://zoom.us/j/2"}]
    [added] = _edit(OURS, {"op": "add", "n": 4, "text": "See [a.mx/b](https://a.mx/b) and [this](https://a.mx/c)"})[1]
    assert added["after"] == "See a.mx/b and this (https://a.mx/c)"
    assert label_text.lines(Action(kind="edit_label", target="activity:35", changes=changes)) == [
        "+ “New one”", "“Hello, class. See the guide first.” → “Hello, class. See the workbook first.”", "− “Bring a pen”",
        "“Zoom: zoom.us/j/1” → “Zoom: Here”", "“Here”: “https://zoom.us/j/1” → “https://zoom.us/j/2”"]
    assert _edit(THEIRS, {"op": "remove", "n": 4})[1] == [
        {"op": "set", "in": "text", "before": "Plain text here\nline two\nline three & more", "after": "Plain text here\nline three & more"}]


@pytest.mark.parametrize("source, edits, why", [
    (OURS, [], label_text.UNREADABLE), (OURS, [_set(99, "x")], label_text.UNREADABLE),
    (OURS, [_set(1, "x"), _set(1, "y")], label_text.UNREADABLE), (OURS, [_set(1, "x"), {"op": "remove", "n": 1}], label_text.UNREADABLE),
    (OURS, [_set(1, "Welcome", "https://a.mx")], label_text.UNREADABLE),  # not a link
    (OURS, [_set(1, "Welcome")], label_text.SAME),
    ("<p>One</p>", [{"op": "remove", "n": 1}], label_text.EMPTY)])
def test_edits_that_make_no_sense_are_refused(source, edits, why):
    with pytest.raises(ReviewError, match=re.escape(why)):
        _edit(source, *edits)


def test_the_same_label_has_the_same_version_whatever_moodle_numbers_its_files():
    first, second = ('<img src="https://m/draftfile.php/5/user/draft/%s/a.png">\r\nHi' % n for n in (11, 222))
    assert label_text.version(first) == label_text.version(second.replace("\r", "")) != label_text.version(first + "!")


# ── Gemini's answer ─────────────────────────────────────────────────────────────────────────────────────────────────

def _answer(*edits, unclear=""):
    return json.dumps({"edits": list(edits), "unclear": unclear})


def test_the_answer_uses_only_addresses_the_professor_gave():
    for edit in (_set(8, "Here", "https://zoom.us/j/2"), {"op": "add", "n": 4, "text": "[Here](https://zoom.us/j/2)", "link": ""},
                 _set(8, "zoom.us/j/2")):
        edits, changes, unclear = label_text.answered(_answer(edit), OURS, "Change the link to zoom.us/j/2")
        assert edits and changes and not unclear
        with pytest.raises(InvalidProposal, match=re.escape(content_agent.UNKNOWN_LINK)):
            label_text.answered(_answer(edit), OURS, "Change the link")
    # One that is already in the label may be used again; nothing but a web address is ever a link.
    assert label_text.answered(_answer({"op": "add", "n": 4, "text": "[Here](https://zoom.us/j/1)", "link": ""}), OURS, "")[0]
    with pytest.raises(InvalidProposal):
        label_text.answered(_answer(_set(8, "Here", "javascript:alert(1).mx")), OURS, "use javascript:alert(1).mx")


def test_a_file_in_the_label_keeps_its_link():
    source = '<p><a href="https://m/draftfile.php/5/user/draft/99/a.pdf">Worksheet</a></p>'
    [edit], _, _ = label_text.answered(_answer(_set(1, "Hoja de trabajo", "a file")), source, "")
    assert _edit(source, edit.model_dump())[0] == source.replace("Worksheet", "Hoja de trabajo")


def test_an_answer_with_html_entities_is_read_as_letters():
    [edit], [change], _ = label_text.answered(_answer(_set(1, "Mi&eacute;rcoles &lt;b&gt;")), OURS, "")
    assert edit.text == change["after"] == "Miércoles <b>" and ">Miércoles &lt;b&gt;</h2>" in _edit(OURS, edit.model_dump())[0]


def test_a_doubt_or_nothing_to_change_leaves_no_edits():
    assert label_text.answered(_answer(unclear="Which  date?"), OURS, "") == ([], [], "Which date?")
    assert label_text.answered(_answer(_set(1, "Welcome")), OURS, "") == ([], [], "")
    for bad in ("nonsense", "{}", _answer({"op": "paint", "n": 1}), _answer(_set(0, "x")), _answer(_set(44, "x"))):
        with pytest.raises(InvalidProposal, match=re.escape(label_text.UNREADABLE)):
            label_text.answered(bad, OURS, "")


# ── The plan ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_plan_names_the_label_and_nothing_else():
    [action] = _plan({"kind": "edit_label", "target": "activity:35", "name": "New title", "description": "New text"})
    assert (action.kind, action.name, action.description) == ("edit_label", None, None)
    assert [entry["id"] for entry in action.affected] == ["35"] and not action.edits
    # A list, or the same label twice, is one action each.
    site = FakeMoodle()
    site.items.append({"id": "38", "name": "Otra", "module": "label", "tab": "9001", "visible": True, "old": True})
    plan = _plan({"kind": "edit_label", "targets": ["activity:35", "activity:38"]}, {"kind": "edit_label", "target": "activity:35"},
                 {"kind": "hide", "target": "activity:31"}, site=site)
    assert [(action.kind, action.affected[0]["id"]) for action in plan] == [("edit_label", "35"), ("edit_label", "38"), ("hide", "31")]


def test_only_a_label_can_be_edited():
    _refused("I can only change the text of a label, not of other activities. Edit “Notas” in Moodle.",
             {"kind": "edit_label", "target": "activity:34"})
    _refused(re.compile("."), {"kind": "edit_label", "target": "section:9001"})
    _refused(re.compile("."), {"kind": "edit_label", "target": "activity:999"})
    _refused(re.compile("."), {"kind": "edit_label"})
    _refused("Tell me what its text should say instead.", {"kind": "rename", "renames": [{"target": "activity:35", "name": "x"}]})


# ── The chat, from the request to Moodle ────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def label(chat, pilot, monkeypatch, tmp_path):  # noqa: F811
    """`ask(*edits)` proposes them for the label “Bienvenida”, whose text is in `text`."""
    _, approve, card, site, synced, engine, course_id = chat
    copies, forms, prompts = [], [], []
    monkeypatch.setattr(publish_section, "keep_copy", lambda course, name, text: copies.append((name, text)) or tmp_path / "copy.html")
    text = {"35": OURS}

    def form(path, target, *, controls=()):
        assert path.endswith(f"update={target['update']}") and target["modulename"] == "label" and controls == ("introeditor[text]",)
        return {"data": {"introeditor[text]": text[target["update"]], "introeditor[format]": "1", "visible": "1"},
                "controls": {"introeditor[text]": "", "coursecontentnotification": ""}, "buttons": ["submitbutton2"],
                "id": target["update"]}

    def submit(path, sent, changes, button, **_):
        forms.append((sent["id"], changes, button))
        text[sent["id"]] = changes["introeditor[text]"].replace("<br>", "<br />")  # as Moodle rewrites it

    site.form, site.submit = form, submit
    client, _, (professor_id, _, _), _, _ = pilot
    csrf = routes_content._csrf(professor_id, course_id)

    class Label:
        def ask(self, *answers, actions=({"kind": "edit_label", "target": "activity:35"},), prompt="Cambia la etiqueta Bienvenida", status="done"):
            left = list(answers)

            def generate(**request):
                prompts.append((request["profile"].name, json.loads(request["contents"])))
                body = left.pop(0) if request["profile"].name == "label_text" else json.dumps(
                    {"message": "Listo.", "actions": list(actions)})
                return gemini.AiResult(ok=True, text=body, calls=1, model="m", tokens_in=10, tokens_out=5)

            monkeypatch.setattr(routes_content.gemini, "generate", generate)
            client.post(f"/courses/{course_id}/content-assistant/propose", data={"csrf": csrf, "hidden": True, "prompt": prompt})
            return wait(settings.owner_email, status=status)

        def refuse(self, job):
            """Approve it, and read why nothing more was done."""
            client.post(f"/courses/{course_id}/content-assistant/{job['id']}/review", data={"csrf": csrf, "decision": "approve"})
            return wait(settings.owner_email, status="failed")["result"]["error"]

    made = Label()
    made.approve, made.card, made.site, made.synced, made.copies, made.forms, made.prompts, made.text, made.course_id = (
        approve, card, site, synced, copies, forms, prompts, text, course_id)
    return made


def test_from_the_request_to_the_new_text_in_moodle(label):
    job = label.ask(_answer(_set(3, "cuaderno"), {"op": "add", "n": 4, "text": "Clase el lunes.", "link": ""}))
    action = job["result"]["proposal"]["actions"][0]
    assert action["changes"][0]["after"] == "Hello, class. See the cuaderno first." and action["version"]
    shown = label.card(job)
    assert "“Hello, class. See the guide first.” → “Hello, class. See the cuaderno first.”" in shown and "+ “Clase el lunes.”" in shown
    assert not label.forms and not label.copies  # nothing before the yes
    # Gemini saw the label's words and no HTML.
    asked = label.prompts[-1][1]
    assert asked["professor_request"] == "Cambia la etiqueta Bienvenida" and "<" not in json.dumps(asked["pieces"])

    job = label.approve(job)
    assert job["result"]["ok"], job["result"]
    [(cmid, sent, button)] = label.forms
    assert cmid == "35" and set(sent) == {"introeditor[text]", "coursecontentnotification"} and sent["coursecontentnotification"] == "0"
    assert button == "submitbutton2" and "Clase el lunes." in label.text["35"] and ">cuaderno<" in label.text["35"]
    assert label.copies == [("label_35", OURS)] and label.synced == [label.course_id]
    assert "Changes verified in Moodle" in label.card(job)


@pytest.mark.parametrize("title, again", [
    ("WelcomeHello, class. See the guide first.Bring a penBri...", True), ("Welcome", False), ("", False), ("Read me first", False)])
def test_the_title_moodle_made_from_the_old_text_is_made_again(label, title, again):
    form = label.site.form
    label.site.form = lambda *args, **kwargs: (lambda made: {**made, "data": {**made["data"], "name": title}})(form(*args, **kwargs))
    label.approve(label.ask(_answer(_set(1, "Hola"))))
    assert label.forms[0][1].get("name") == ("" if again else None)  # one the professor chose stays


def test_the_whole_text_of_a_short_label_is_its_title():
    assert label_text._automatic("Hola a todos & más", "<p>Hola <b>a todos</b> &amp; más</p>")


def test_a_label_that_changed_after_the_proposal_is_not_touched(label):
    job = label.ask(_answer(_set(1, "Hola")))
    label.text["35"] = OURS.replace("Welcome", "Bienvenidos")
    assert label.refuse(job) == label_text.CHANGED and not label.forms and not label.copies


def _differs(*_, **__):
    raise content_moodle.MoodleSourceError("Moodle did not keep the text as approved.")


def test_no_copy_no_change_and_a_text_moodle_did_not_keep_is_said(label, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(publish_section, "keep_copy", lambda *_: None)
        assert label.refuse(label.ask(_answer(_set(1, "Hola")))) == label_text.NO_COPY and not label.forms
    label.site.submit = lambda *_, **__: None
    monkeypatch.setattr(content_lesson, "verify_description", _differs)
    assert label.refuse(label.ask(_answer(_set(1, "Hola")))) == label_text.UNVERIFIED


def test_a_doubt_is_a_question_with_nothing_to_approve(label):
    job = label.ask(_answer(unclear="¿Qué fecha?"))
    assert job["result"]["proposal"]["actions"] == [] and "¿Qué fecha?" in json.dumps(job["result"], ensure_ascii=False)
    job = label.ask(_answer(_set(1, "Welcome")), status="failed")
    assert job["result"]["error"] == label_text.SAME and not label.forms


def test_a_wrong_answer_is_asked_again_once(label):
    job = label.ask(_answer(_set(44, "x")), _answer(_set(1, "Hola")))
    assert job["result"]["proposal"]["actions"][0]["edits"][0]["text"] == "Hola"
    assert label.prompts[-1][1]["validation_feedback"] and [name for name, _ in label.prompts].count("label_text") == 2


def test_each_label_asks_whether_there_is_credit_left(label, monkeypatch):
    left = [(True, ""), (False, "monthly")]
    monkeypatch.setattr(routes_content.budget, "check", lambda *_, **__: left.pop(0))
    job = label.ask(status="failed")
    assert not left and [name for name, _ in label.prompts] == ["content_agent"] and job["result"]["error"]


def test_other_changes_in_the_same_request_stay(label):
    both = ({"kind": "edit_label", "target": "activity:35"}, {"kind": "hide", "target": "activity:31"})
    job = label.approve(label.ask(_answer(_set(1, "Hola")), actions=both))
    assert job["result"]["ok"] and label.site.calls == [("cm_hide", [31])] and ">Hola<" in label.text["35"]
    job = label.ask(_answer(_set(1, "Hola")), actions=both[:1] + ({"kind": "hide", "target": "activity:33"},))
    assert [action["kind"] for action in job["result"]["proposal"]["actions"]] == ["hide"]  # the label already says it


def test_a_long_translation_can_still_be_approved(label):
    label.text["35"] = "".join(f"<p>Parte {n}</p>" for n in range(1, 201))
    job = label.approve(label.ask(_answer(*(_set(n, f"Part {n}") for n in range(1, 201)))))
    assert job["result"]["ok"] and "<p>Part 200</p>" in label.text["35"] and "Parte" not in label.text["35"]


def test_more_than_five_labels_wait(label):
    for n in range(50, 56):
        label.site.items.append({"id": str(n), "name": f"L{n}", "module": "label", "tab": "9001", "visible": True, "old": True})
    job = label.ask(actions=[{"kind": "edit_label", "targets": [f"activity:{n}" for n in range(50, 56)]}], status="failed")
    assert job["result"]["error"] == label_text.TOO_MANY


def test_the_history_and_the_memory_say_what_changed():
    [action] = _plan({"kind": "edit_label", "target": "activity:35"})
    action.edits, action.changes = [TextEdit(op="set", n=1, text="Hola")], [
        {"op": "set", "in": "heading", "before": "Welcome", "after": "Hola"}]
    proposal = content_agent.Proposal(message="Listo.", actions=[action])
    assert not content_agent.eligible_for_auto_approval(proposal, hidden=True)
    assert 'edit_label "Bienvenida" ("Welcome" → "Hola")' in content_history.outcome({"result": {"proposal": proposal.model_dump(mode="json")}})
    event = course_history.SAY["edit_label"].format(name="Bienvenida")
    assert event == "Changed the text of the label “Bienvenida”"
    assert i18n.translate(event, "es") == "Se cambió el texto de la etiqueta «Bienvenida»"
    for sentence in label_text.WORDS:
        assert i18n.translate(sentence, "es") != sentence
