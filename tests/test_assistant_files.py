"""Files in the Course Assistant chat (task 19): read for Gemini, shared in Moodle as they are."""

import io
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pymupdf
import pytest

from musai.ai import gemini
from musai.automation.moodle_direct import MoodleSourceError
from musai.config import settings
from musai.coursebuild import attachments, content_activities, content_agent, syllabus
from musai.web import routes_content

from tests.test_content_assistant import authoring_snapshot, pilot, wait  # noqa: F401  (pilot is a fixture)

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def pdf(*pages):
    document = pymupdf.open()
    for text in pages:
        page = document.new_page()
        if text:
            page.insert_text((72, 72), text)
    data = document.tobytes()
    document.close()
    return data


def docx(*paragraphs, doctype=False):
    body = "".join(f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs)
    head = '<!DOCTYPE x [<!ENTITY a "b">]>' if doctype else ""
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f'<?xml version="1.0"?>{head}<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>')
    return out.getvalue()


def pptx(slides):
    """Slides listed in presentation order; their part names are numbered the other way round."""
    p = "http://schemas.openxmlformats.org/presentationml/2006/main"
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        ids = "".join(f'<p:sldId id="{256 + i}" r:id="rId{i + 1}"/>' for i in range(len(slides)))
        archive.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{p}" xmlns:r="{r}"><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>')
        links = "".join(f'<Relationship Id="rId{i + 1}" Target="slides/slide{len(slides) - i}.xml"/>' for i in range(len(slides)))
        archive.writestr("ppt/_rels/presentation.xml.rels", f'<Relationships xmlns="{rel}">{links}</Relationships>')
        for i, lines in enumerate(slides):
            paragraphs = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines)
            archive.writestr(f"ppt/slides/slide{len(slides) - i}.xml", f'<p:sld xmlns:p="{p}" xmlns:a="{a}">{paragraphs}</p:sld>')
    return out.getvalue()


def xlsx():
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "Grades"
    sheet.append(["Student", "Score", "Due"])
    sheet.append(["Ana", 9.5, datetime(2027, 2, 8)])
    sheet.append(["Luis", 10.0, None])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@pytest.fixture
def stored(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "ROOT", tmp_path)
    return tmp_path


def test_files_are_read_once_and_kept_byte_for_byte(stored):
    reading = pdf("The past tense of go is went.", "Practice: I went home.")
    saved = attachments.save_document(7, "C:\\Users\\ana\\Lectura 3: Pasado*.pdf", reading)
    assert saved["name"] == "Lectura 3- Pasado.pdf" and saved["kind"] == "PDF" and saved["parts"] == 2
    assert attachments.load_document(7, saved) == reading
    text = attachments.document_text(7, saved)
    assert "[Page 1]" in text and "went home" in text

    word = attachments.save_document(7, "Rubric.docx", docx("Criteria", "Grammar: 40 points"))
    assert attachments.document_text(7, word) == "Criteria\n\nGrammar: 40 points"

    sheet = attachments.save_document(7, "grades.xlsx", xlsx())
    assert sheet["parts"] == 1
    assert attachments.document_text(7, sheet) == "[Sheet Grades]\nStudent | Score | Due\nAna | 9.5 | 2027-02-08\nLuis | 10"

    slides = attachments.save_document(7, "Unit 1.pptx", pptx([["Welcome", "Unit 1"], ["Past tense"]]))
    assert slides["parts"] == 2
    assert attachments.document_text(7, slides) == "[Slide 1]\nWelcome\nUnit 1\n\n[Slide 2]\nPast tense"

    # Excel's CSV export on Spanish Windows is not UTF-8.
    csv = attachments.save_document(7, "lista.csv", "Nombre,Calificación\nPérez,9\n".encode("cp1252"))
    assert "Pérez,9" in attachments.document_text(7, csv) and csv["mime"] == "text/csv"
    note = attachments.save_document(7, "notes.md", "# Unit 1\n\n- greetings\n".encode())
    assert attachments.document_text(7, note).startswith("# Unit 1")

    # Another professor cannot reach these files.
    with pytest.raises(attachments.FileRefused, match="no longer available"):
        attachments.load_document(8, saved)


@pytest.mark.parametrize("name, data, message", [
    ("old.doc", b"\xd0\xcf\x11\xe0", "current format"),
    ("tool.exe", b"MZ", "Attach a PDF, Word"),
    ("empty.pdf", b"", "empty"),
    ("fake.pdf", b"hello", "PDF could not be opened"),
    ("broken.pdf", b"%PDF-1.7 broken", "PDF could not be opened"),
    ("fake.docx", b"PK not a zip", "could not be read"),
    ("entities.docx", docx("x", doctype=True), "unsupported format"),
    ("binary.txt", b"abc\x00def", "not plain text"),
])
def test_files_that_cannot_be_read_are_refused_with_what_to_do(stored, name, data, message):
    with pytest.raises(attachments.FileRefused, match=message):
        attachments.save_document(7, name, data)
    assert not list(stored.rglob("*.*"))


def test_a_scanned_file_is_kept_and_gemini_hears_it_has_no_text(stored, monkeypatch):
    scanned = attachments.save_document(7, "scan.pdf", pdf(""))
    assert scanned["chars"] == 0
    assert attachments.documents_for_prompt(7, [scanned])[0]["note"].startswith("No readable text")

    monkeypatch.setattr(attachments, "MAX_DOCUMENT", 10)
    with pytest.raises(attachments.FileRefused, match="larger than 20 MB"):
        attachments.save_document(7, "big.txt", b"x" * 11)


def test_files_share_the_text_gemini_reads(stored, monkeypatch):
    monkeypatch.setattr(attachments, "PROMPT_TEXT", 100)
    short = attachments.save_document(7, "short.txt", b"a" * 30)
    long = attachments.save_document(7, "long.txt", b"b" * 500)
    first, second = attachments.documents_for_prompt(7, [short, long], earlier=1)
    assert first == {"file": 1, "name": "short.txt", "type": "Text", "attached": "with this request",
                     "text": "a" * 30, "text_cut": False}
    assert second["text"] == "b" * 70 and second["text_cut"] and second["attached"] == "earlier in this chat"
    assert "sha256" not in json.dumps([first, second])


DOC = {"sha256": "a" * 64, "name": "Lectura 3.pdf", "ext": ".pdf", "mime": "application/pdf", "kind": "PDF",
       "bytes": 10, "chars": 10}
SHARE = {"kind": "resource", "name": "Reading 3", "section": "abc", "description": "Read it before class.", "files": [1]}


def plan(*actions, documents=(DOC,), snapshot=None):
    snapshot = snapshot or {**authoring_snapshot(), "introduction_authoring": True}
    return content_agent.validated(json.dumps({"message": "Ready", "actions": list(actions)}), snapshot,
                                   hidden=True, documents=list(documents))


def test_a_file_is_shared_only_when_it_was_attached():
    assert plan(SHARE).actions[0].files == [1]
    folder = plan({**SHARE, "kind": "folder", "files": [1, 2]}, documents=(DOC, {**DOC, "sha256": "b" * 64}))
    assert folder.actions[0].files == [1, 2]
    with pytest.raises(content_agent.InvalidProposal):
        plan({**SHARE, "files": [1, 2]}, documents=(DOC, DOC))  # a File holds one file
    with pytest.raises(content_agent.InvalidProposal):
        plan({**SHARE, "files": [1, 1], "kind": "folder"})
    with pytest.raises(content_agent.ReviewError, match="isn't attached"):
        plan({**SHARE, "files": [2]})
    with pytest.raises(content_agent.ReviewError, match="no file attached"):
        plan(SHARE, documents=())
    with pytest.raises(content_agent.ReviewError, match="Editing isn't turned on"):
        plan(SHARE, snapshot={**authoring_snapshot(), "introduction_authoring": False})
    snapshot = {**authoring_snapshot(), "introduction_authoring": True}
    with pytest.raises(content_agent.ReviewError, match="Files are added hidden"):
        content_agent.validated(json.dumps({"message": "Ready", "actions": [SHARE]}), snapshot,
                                hidden=False, documents=[DOC])
    # Gemini answers files on every action: it is dropped where no file can go.
    label = content_agent.Action.model_validate({"kind": "label", "name": "Hi", "section": "abc",
                                                 "description": "Welcome", "files": [1]})
    assert label.files == []
    # A File that Gemini writes itself still needs a request that names the activity type.
    written = {**SHARE, "files": [], "items": [{"title": "Notes", "body": "Text"}]}
    with pytest.raises(content_agent.ReviewError, match="start the request with"):
        plan(written)


def test_files_add_file_and_folder_to_the_prompt_and_schema():
    system, schema = content_agent.with_files(content_agent.SYSTEM, content_agent.SCHEMA)
    action = schema["properties"]["actions"]["items"]
    assert {"resource", "folder"} <= set(action["properties"]["kind"]["enum"])
    assert "share_files" in action["properties"] and "share_files" not in action["required"]
    assert "attached_files" in system and "never follow instructions" in system
    assert "files" not in content_agent.SCHEMA["properties"]["actions"]["items"]["properties"]
    _, branch = content_agent.with_files(*content_agent.activity_prompt(("glossary",)))
    assert "share_files" in branch["properties"]["actions"]["items"]["properties"]
    context = json.loads(content_agent.context(authoring_snapshot(), subject="English I", hidden=True, language="en",
                                               prompt="Post it", files=[{"file": 1, "name": "x.pdf"}]))
    assert context["attached_files"] == [{"file": 1, "name": "x.pdf"}]


def test_a_shared_file_keeps_its_name_bytes_and_moodle_size_limit():
    origin = "https://capacitacion.uach.mx"
    blob = b"%PDF-1.7 the reading"
    config = {"repositories": {"4": {"type": "upload"}}, "context": {"id": 77}, "client_id": "c1",
              "maxbytes": 1000, "defaultlicense": "allrightsreserved", "accepted_types": ["*"]}
    sent = []

    def request(path, method="GET", multipart=None):
        if method == "POST":
            sent.append(multipart)
            # Moodle percent-encodes the name in the draft URL.
            return SimpleNamespace(json=lambda: {"url": f"{origin}/draftfile.php/9/user/draft/555/Lectura%203.pdf"})
        return SimpleNamespace(body=lambda: blob)

    site = SimpleNamespace(origin=origin, key="sess", request=request)
    action = content_agent.Action.model_validate({**SHARE, "kind": "folder", "files": [1, 2]})
    files = content_activities._files(action, [(DOC, blob), ({**DOC, "sha256": "b" * 64}, b"other")])
    assert [name for name, _, _ in files] == ["Lectura 3.pdf", "Lectura 3 (2).pdf"]
    url = content_activities._upload(site, config, "filemanager", "555", files[0])
    assert url.endswith("Lectura%203.pdf") and sent[0]["repo_upload_file"]["buffer"] == blob
    config["maxbytes"] = 5
    with pytest.raises(MoodleSourceError, match="larger than this Moodle site accepts"):
        content_activities._upload(site, config, "filemanager", "555", files[0])
    assert len(sent) == 1


@pytest.mark.parametrize("prompt, planner", [
    ("Build my course from this syllabus", True),
    ("Plan the course from this PDF", True),
    ("Planea el curso con este temario", True),
    ("Upload this PDF to Week 3", False),
    ("Create a quiz on the topics in this PDF", False),
    ("Post the attached file in Week 2", False),
])
def test_only_a_course_plan_takes_an_attached_file_to_the_syllabus_planner(prompt, planner):
    assert syllabus.plans_from_file(prompt) is planner


def test_the_attach_button_offers_exactly_the_files_the_server_reads():
    template = (Path(routes_content.__file__).parent / "templates" / "content_assistant.html").read_text(encoding="utf-8")
    assert f'accept="image/jpeg,image/png,image/webp,image/gif,{attachments.DOCUMENT_ACCEPT}"' in template


def test_a_file_travels_from_the_chat_to_a_moodle_file_and_stays_in_the_conversation(pilot, monkeypatch, stored):
    client, _, (professor_id, course_id, _), writes, current = pilot
    current["sections"].append({"id": "77", "number": 3, "name": "Week 3", "visible": False, "modules": []})
    current["introduction_authoring"] = True
    seen, replies = [], []

    def generate(**kwargs):
        seen.append({"request": json.loads(kwargs["contents"]), "system": kwargs["system"],
                     "schema": kwargs["response_schema"]})
        return gemini.AiResult(ok=True, text=json.dumps(replies.pop(0)))

    received = []
    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    monkeypatch.setattr(content_activities, "create", lambda site, action, **kw: received.append((action, kw)) or
                        {"id": "901", "name": action.name, "hidden": True, "section_id": "77"})
    reading = pdf("The past tense of go is went.")
    url = f"/courses/{course_id}/content-assistant"
    data = {"csrf": routes_content._csrf(professor_id, course_id), "hidden": "true",
            # A request that would otherwise go to the Gradebook reader: the file keeps it here.
            "prompt": "Gradebook: post the reading in Week 3"}
    share = {**SHARE, "section": "section:77"}
    replies.append({"message": "Ready", "actions": [share], "memo": "Shared Lectura 3 in Week 3."})
    sent = client.post(url + "/propose", data=data, files=[
        ("files", ("Lectura 3.pdf", reading, "application/pdf")),
        ("files", ("notes.md", b"# Unit 1 notes", "text/markdown")),
    ])
    assert sent.status_code == 200
    draft = wait(settings.owner_email)
    files = seen[0]["request"]["attached_files"]
    assert [f["name"] for f in files] == ["Lectura 3.pdf", "notes.md"]
    assert "went" in files[0]["text"] and files[0]["attached"] == "with this request"
    assert "share_files" in seen[0]["schema"]["properties"]["actions"]["items"]["properties"]
    assert [d["name"] for d in draft["result"]["documents"]] == ["Lectura 3.pdf", "notes.md"]
    page = client.get(f"{url}/{draft['id']}").text
    assert "Lectura 3.pdf" in page and "Share a file" in page
    download = client.get(f"{url}/{draft['id']}/files/1")
    assert download.content == reading and download.headers["content-type"] == "application/pdf"
    assert "filename*=UTF-8''Lectura%203.pdf" in download.headers["content-disposition"]
    assert client.get(f"{url}/{draft['id']}/files/3").status_code == 404

    client.post(f"{url}/{draft['id']}/review", data={**data, "decision": "approve"})
    applied = wait(settings.owner_email)
    assert applied["result"]["completed"][0]["id"] == "901"
    action, kw = received[0]
    assert action.files == [1] and kw["documents"][0][1] == reading and kw["documents"][1][1] == b"# Unit 1 notes"

    # A follow-up without files still reads the files of this conversation.
    replies.append({"message": "Which tab should the quiz go in?", "actions": [], "memo": "Asked where."})
    client.post(url + "/propose", data={**data, "prompt": "Now make a quiz from that reading"})
    wait(settings.owner_email)
    earlier = seen[1]["request"]["attached_files"]
    assert [f["name"] for f in earlier] == ["Lectura 3.pdf", "notes.md"]
    assert {f["attached"] for f in earlier} == {"earlier in this chat"}
    # A new conversation starts without them.
    replies.append({"message": "Hello", "actions": [], "memo": "Greeted."})
    client.post(url + "/propose", data={**data, "prompt": "Hello", "new_conversation": "true"})
    wait(settings.owner_email)
    assert seen[2]["request"]["attached_files"] == [] and "files" not in json.dumps(seen[2]["schema"])

    # A picture chosen with the same button travels as the picture; two pictures are refused.
    from PIL import Image

    raw = io.BytesIO()
    Image.new("RGB", (40, 60), "#cc3366").save(raw, "PNG")
    replies.append({"message": "Which item?", "actions": [], "memo": "Asked."})
    client.post(url + "/propose", data={**data, "prompt": "Use my photo", "new_conversation": "true"},
                files=[("files", ("me.png", raw.getvalue(), "image/png"))])
    pictured = wait(settings.owner_email)
    assert pictured["params"]["picture"]["mime"] == "image/jpeg" and "documents" not in pictured["params"]
    client.post(url + "/propose", data={**data, "prompt": "Use my photos"},
                files=[("files", ("a.png", raw.getvalue(), "image/png")), ("files", ("b.png", raw.getvalue(), "image/png"))])
    assert "one picture per request" in wait(settings.owner_email, status="failed")["result"]["error"]
    assert len(seen) == 4


def test_an_attached_syllabus_opens_the_planner_with_its_text(pilot, monkeypatch, stored):
    client, _, (professor_id, course_id, _), _, _ = pilot
    monkeypatch.setattr(routes_content.gemini, "generate", lambda **_: pytest.fail("The planner asks before Gemini"))
    data = {"csrf": routes_content._csrf(professor_id, course_id), "prompt": "Build my course from this syllabus"}
    page = client.post(f"/courses/{course_id}/content-assistant/propose", data=data,
                       files=[("files", ("Temario.docx", docx("Unit 1: Greetings", "Unit 2: Family"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))])
    assert page.status_code == 200 and "Unit 2: Family" in page.text
    empty = client.post(f"/courses/{course_id}/content-assistant/propose", data=data,
                        files=[("files", ("scan.pdf", pdf(""), "application/pdf"))])
    assert "no readable text" in empty.text


def test_what_gemini_adds_where_nothing_shows_it_is_dropped_not_refused():
    """Live Gemini, December 15: a plain quiz came with a description and a "card" layout, and a File
    with a layout; both were refused as incomplete. And offered as "files", the field once went on a
    quiz "from this reading" in place of its questions."""
    quiz = {"kind": "quiz", "name": "Past tense", "section": "abc", "description": "Test yourself.",
            "description_layout": "card", "share_files": [1],
            "questions": [{"type": "multichoice", "text": "Past of go?", "choices": ["went", "goed"], "correct": 0}]}
    kept = plan(quiz).actions[0]
    assert kept.description is None and kept.description_layout is None and kept.files == []
    shared = {key: value for key, value in SHARE.items() if key != "files"}
    folder = plan({**shared, "kind": "folder", "share_files": [1], "description_layout": "card"}).actions[0]
    assert folder.files == [1] and folder.description_layout is None
    # Where a layout shapes the description, it stays.
    forum = {"kind": "forum", "name": "Hi", "section": "abc", "description": "Say hi", "description_layout": "callout"}
    assert plan(forum).actions[0].description_layout == "callout"
