import json
import threading
import time
from datetime import datetime, timedelta
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select

from musai import activitysync, jobs
from musai.ai import gemini
from musai.automation.moodle_direct import MoodleSourceError
from musai.config import settings
from musai.coursebuild import content_agent, content_history, content_lesson, content_moodle
from musai.models import Activity, Course, JobRequest, Professor, ProfessorContentPreferences
from musai.semesters import ensure_current_semester
from musai.web.app import app
from musai.web import routes_content, routes_course, routes_syllabus, routes_transfer

SNAPSHOT = {"format": "onetopic", "formats": ["onetopic", "topics", "weeks"], "sections": [], "quizzes": []}
QUIZ = {"kind": "quiz", "name": "Greetings", "section": "section:123", "questions": [
    {"text": "Which is a greeting?", "choices": ["Hello", "A chair"], "correct": 0},
]}


def wait(owner, *, status="done", kind=routes_content.KIND):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = jobs.recent(owner=owner, kind=kind)[0]
        if job["status"] == status:
            return job
        time.sleep(0.02)
    pytest.fail(f"Content job did not reach {status}: {job}")


@pytest.fixture
def pilot(tmp_path, sign_in, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'authoring.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    for module in (routes_content, routes_course, routes_syllabus, routes_transfer, jobs):
        monkeypatch.setattr(module, "engine", engine)
    monkeypatch.setattr(settings, "moodle_development_space_enabled", True)
    monkeypatch.setattr(routes_content, "resolve_for_professor", lambda _: object())
    writes = []
    current = deepcopy(SNAPSHOT)

    class Moodle:
        origin = "https://capacitacion.uach.mx"
        course_id = "162"

        def snapshot(self):
            return deepcopy(current)

        def state(self):
            return {
                "section": [{**tab, "title": tab["name"]} for tab in current["sections"]],
                "cm": [{**quiz, "sectionid": quiz["section"], "module": "quiz", "visible": not quiz.get("hidden")}
                       for quiz in current["quizzes"]],
            }

        def section(self, name, *, hidden, progress):
            current["sections"].append({"id": "123", "number": 1, "name": name, "visible": not hidden})
            writes.append(("section", name, hidden))
            return {"id": "123", "name": name, "hidden": hidden}

        def quiz(self, action, *, hidden, progress):
            assert action.section_id == "123" and action.shuffle
            current["quizzes"].append({"id": "456", "name": action.name, "section": action.section_id, "hidden": hidden})
            writes.append(("quiz", action.name, hidden))
            return {"id": "456", "name": action.name, "hidden": hidden, "questions": 1}

        def change_existing(self, action, *, progress):
            assert action.kind == "remove_quiz"
            quiz = action.affected[0]
            writes.append(("remove_quiz", quiz["id"]))
            return {"name": quiz["name"], "removed_id": quiz["id"]}

    @contextmanager
    def connect(idc, _, *, host="capacitacion.uach.mx"):
        assert idc == 162 and host == "capacitacion.uach.mx"
        yield Moodle()

    def generate(**kwargs):
        assert kwargs["profile"].model == "gemini-flash-lite-latest"
        prompt = json.loads(kwargs["contents"])["professor_request"]
        actions = [QUIZ] if "quiz" in prompt else [{"kind": "section", "name": "abc"}]
        return gemini.AiResult(ok=True, text=json.dumps({"message": "Ready", "actions": actions}))

    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    owner = settings.owner_email
    with Session(engine) as sess:
        professor = Professor(email=owner)
        semester = ensure_current_semester(sess)
        sess.add(professor)
        sess.flush()
        course = Course(professor_id=professor.id, semester_id=semester.id, subject="English I",
                        level=1, group_code="FCCF_Eng_I", moodle_course_id="162", moodle_env="staging")
        prod = Course(professor_id=professor.id, semester_id=semester.id, subject="English I",
                      level=1, group_code="PROD", moodle_course_id="162", moodle_server="virtual3")
        sess.add_all([course, prod])
        sess.flush()
        ids = professor.id, course.id, prod.id
        sess.commit()
    return sign_in(TestClient(app), email=owner), engine, ids, writes, current


def test_a_course_opens_on_course_assistant(pilot, monkeypatch):
    client, _, (_, course_id, prod_id), _, _ = pilot
    home = f"/courses/{course_id}"
    opened = client.get(home, follow_redirects=False)
    assert opened.status_code == 200
    assert '<title>FCCF_Eng_I · Course Assistant · MUS+AI</title>' in opened.text
    assert "MUS+AI Course Assistant" in opened.text
    assert 'id="content-prompt-form"' in opened.text
    assert f'href="{home}/scheduled"' in opened.text and f'href="{home}/history"' in opened.text
    assert client.get(f"{home}/workspace/content").status_code == 200

    overview = client.get(f"{home}/overview")
    assert overview.status_code == 200
    assert overview.template.name == "course_overview.html"
    saved = client.post(f"{home}/faculty", data={"name": "Education"}, follow_redirects=False)
    assert saved.status_code == 303
    assert saved.headers["location"] == f"{home}/overview"

    # With COURSE_AUTHORING off, a production course offers quiz settings only.
    monkeypatch.setattr(settings, "course_authoring", False)
    production = client.get(f"/courses/{prod_id}")
    assert production.status_code == 200
    assert "Ask to change a quiz’s dates, time limit, or number of attempts." in production.text
    assert 'id="content-prompt-form"' in production.text
    assert 'name="auto_approve"' not in production.text
    # On (the default), the professor's own course on a Moodle host is open for authoring.
    monkeypatch.setattr(settings, "course_authoring", True)
    production = client.get(f"/courses/{prod_id}")
    assert "Ask to change a quiz’s dates, time limit, or number of attempts." not in production.text


def test_resource_colors_render_inline_and_reject_arbitrary_css():
    from pydantic import ValidationError

    fields = {"kind": "label", "name": "Introduction", "section": "Week 1", "description": "Read <these> instructions."}
    styled = content_agent.Action.model_validate({
        **fields, "description_style": {"background": "#112233", "accent": "#EE9966"},
    })
    html = content_lesson.render_description(styled)
    assert "<style" not in html and "<link" not in html
    assert "background:#112233" in html and "border-left:4px solid #EE9966" in html
    assert '<p style="color:#ffffff">Read &lt;these&gt; instructions.</p>' in html
    with pytest.raises(ValidationError):
        content_agent.Action.model_validate({**fields, "description_style": {"text": "#000; color:red"}})


def test_gemini_flat_label_colors_reach_the_rendered_label():
    """Gemini dropped the nested description_style object, so every label rendered in the default green."""
    from pydantic import ValidationError

    item = content_agent.SCHEMA["properties"]["actions"]["items"]
    assert "description_style" not in item["properties"]
    assert set(content_agent.COLOR_FIELDS) <= set(item["required"])

    fields = {"kind": "label", "name": "Hello, Jorge!", "section": "section:901", "description": "**Hello, Jorge!**"}
    black = content_agent.Action.model_validate({
        **fields, "background_color": "#000000", "text_color": "FFFFFF", "accent_color": "#f0a",
    })
    assert black.description_style == {"background": "#000000", "text": "#FFFFFF", "accent": "#ff00aa"}
    html = content_lesson.render_description(black)
    assert "background:#000000" in html and "#edf6f2" not in html and "#b8d2c8" not in html
    assert '<strong style="color:#FFFFFF">Hello, Jorge!</strong>' in html

    plain = content_agent.Action.model_validate({**fields, "background_color": "", "text_color": "", "accent_color": ""})
    assert plain.description_style == {}
    assert "background:#edf6f2" in content_lesson.render_description(plain)

    tab = content_agent.Action.model_validate({"kind": "section", "name": "Week 1", "section": "", "description": "",
                                               "background_color": "#000000", "text_color": "", "accent_color": ""})
    assert tab.description_style == {}
    with pytest.raises(ValidationError):
        content_agent.Action.model_validate({**fields, "background_color": "black"})

    branch_schema = content_agent.activity_prompt(("label",))[1]["properties"]["actions"]["items"]
    assert set(content_agent.COLOR_FIELDS) <= set(branch_schema["required"])


def test_recent_requests_are_bounded_to_this_course_and_professor(pilot, monkeypatch):
    client, engine, (professor_id, course_id, other_course), writes, _ = pilot
    owner = settings.owner_email

    def request(number, *, target=course_id, actor=owner, kind=content_history.CONTENT_KIND):
        return JobRequest(kind=kind, status="done", requested_by=actor,
                          params_json=json.dumps({"target": target, "prompt": f"Request {number}"}))

    with Session(engine) as sess:
        for number in range(8):
            sess.add(request(number))
        syllabus = request(8, kind=content_history.SYLLABUS_KIND)
        sess.add(syllabus)
        sess.add(request(9, target=other_course))
        sess.add(request(10, actor="other-professor@uach.mx"))
        latest = request(11)
        sess.add(latest)
        sess.flush()
        syllabus_id = syllabus.id
        sess.commit()

    home = f"/courses/{course_id}/workspace/content"
    page = client.get(home)
    assert page.headers["cache-control"] == "private, no-store"
    assert [turn["prompt"] for turn in page.context["recent_requests"]] == [
        f"Request {n}" for n in (8, 7, 6, 5, 4, 3)
    ]
    assert 'data-edit-saved-prompt' in page.text
    assert f'{home}?plan={syllabus_id}#syllabus-workflow' in page.text
    assert client.get(f"{home}?plan={syllabus_id}").context["plan_job"]["id"] == syllabus_id

    payloads = []

    def generate(**kwargs):
        payloads.append(json.loads(kwargs["contents"]))
        return gemini.AiResult(ok=True, text='{"message":"Ready","actions":[]}')

    monkeypatch.setattr(gemini, "generate", generate)
    client.post(f"/courses/{course_id}/content-assistant/propose", data={
        "prompt": "Make a new tab called Introductions", "csrf": routes_content._csrf(professor_id, course_id),
    })
    wait(owner)
    assert payloads[0]["professor_request"] == "Make a new tab called Introductions"
    assert "Request 8" not in json.dumps(payloads[0])
    assert "previous_requests" not in payloads[0]
    assert not writes


def test_edited_syllabus_builds_once_with_hidden_content(pilot, monkeypatch):
    from tests.test_syllabus import MINI_SYLLABUS

    client, _, (professor_id, course_id, prod_id), writes, state = pilot
    monkeypatch.setattr(gemini, "generate", lambda **_: pytest.fail("Draft editing and building are local"))
    monkeypatch.setattr(activitysync, "after_write", lambda *args, **kwargs: {"status": "done"})
    original_connect = routes_content.content_moodle.connect
    received = []

    @contextmanager
    def connect(*args, **kwargs):
        with original_connect(*args, **kwargs) as site:
            def section(name, *, hidden, progress):
                sid = str(123 + len(state["sections"]))
                state["sections"].append({"id": sid, "number": int(sid) - 122, "name": name, "visible": not hidden})
                writes.append("section")
                return {"id": sid, "name": name, "hidden": hidden}

            site.section = section
            site.quiz = lambda action, **kwargs: resource(site, action, syllabus_build=True, **kwargs)
            yield site

    def resource(site, action, *, hidden, progress, syllabus_build):
        assert hidden and syllabus_build
        assert any(tab["id"] == action.section_id and tab["name"] == action.section for tab in state["sections"])
        received.append(action)
        writes.append(action.kind)
        return {"id": str(200 + len(writes)), "name": action.name, "hidden": hidden}

    monkeypatch.setattr(content_moodle, "connect", connect)
    monkeypatch.setattr(content_lesson, "resource", resource)
    home = f"/courses/{course_id}"
    intake = client.post(f"{home}/content-assistant/propose", data={
        "prompt": "Use my syllabus to draft three topics", "csrf": routes_content._csrf(professor_id, course_id),
    })
    plan_id = intake.context["plan_job"]["id"]
    csrf = intake.context["syllabus_csrf"]
    preview = client.post(f"{home}/syllabus", data={"csrf": csrf, "plan_id": plan_id},
                          files={"file": ("mock.md", MINI_SYLLABUS, "text/markdown")})
    assert "Approve and build" in preview.text
    edit_url = f"{home}/syllabus/{plan_id}/activities/0/0"
    data = {"csrf": csrf, "revision": 0, "question_index": 0, "text": "Which response is observable?",
            "choice": ["The example is boring.", "There are two examples.", "It makes no sense."], "correct": 1}
    assert client.post(edit_url, data={**data, "csrf": "invalid"}).status_code == 403
    assert client.post(edit_url, data={**data, "choice": ["Same", "Same"]}).status_code == 422
    assert client.post(edit_url.replace("/0/0", "/0/99"), data=data).status_code == 404
    assert client.post(edit_url, data=data, headers={"Accept": "application/json"}).status_code == 204
    plan_url = f"{home}/workspace/content?plan={plan_id}"
    assert client.post(edit_url, data=data).status_code == 409
    activity = client.post(edit_url, data={"csrf": csrf, "revision": 1, "title": "Observation check",
                                           "description": "Select the observable response."})
    updated = activity.context["plan_job"]["result"]["plan"]["sections"][0]["tasks"][0]
    assert updated["title"] == "Observation check" and updated["questions"][0]["correct"] == 1
    assert not writes

    build_url = f"{home}/syllabus/{plan_id}/build"
    assert client.post(build_url, data={"csrf": csrf, "revision": 1}).status_code == 409
    forbidden = client.post(build_url.replace(home, f"/courses/{prod_id}"), data={
        "csrf": routes_syllabus._token(SimpleNamespace(id=professor_id), SimpleNamespace(id=prod_id)),
        "revision": 2,
    })
    assert forbidden.status_code == 404  # this plan belongs to the other course
    approved = client.post(build_url, data={"csrf": csrf, "revision": 2}, follow_redirects=False)
    assert approved.status_code == 303
    again = client.post(build_url, data={"csrf": csrf, "revision": 2}, follow_redirects=False)
    assert again.headers["location"] == approved.headers["location"]
    applied = wait(settings.owner_email)
    assert applied["result"]["syllabus_plan_id"] == plan_id
    assert writes == ["section", "quiz", "forum", "section", "book", "assignment", "section", "forum", "assignment"]
    assert received[0].description == "Select the observable response."
    assert received[0].questions[0].text == "Which response is observable?"
    assert received[0].questions[0].choices[received[0].questions[0].correct] == "There are two examples."
    assert 'View build progress' in client.get(plan_url).text
    assert client.post(edit_url, data={**data, "revision": 2}).status_code == 409


def test_a_picture_travels_from_the_request_to_the_label(pilot, monkeypatch, tmp_path):
    import io
    from PIL import Image
    from musai.coursebuild import attachments

    client, _, (professor_id, course_id, _), writes, current = pilot
    current["sections"].append({"id": "77", "number": 3, "name": "Week 3", "visible": False, "modules": []})
    current["introduction_authoring"] = True
    monkeypatch.setattr(attachments, "ROOT", tmp_path)
    seen = []

    def generate(**kwargs):
        seen.append(json.loads(kwargs["contents"]))
        label = {"kind": "label", "name": "Meet your professor", "section": "section:77",
                 "description": "Hi! I'm your English teacher.", "image": True, "image_alt": "Photo of the professor"}
        return gemini.AiResult(ok=True, text=json.dumps({"message": "Ready", "actions": [label]}))

    received = []
    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    monkeypatch.setattr(routes_content.content_lesson, "resource",
                        lambda site, action, **kw: received.append((action, kw)) or
                        {"id": "900", "name": action.name, "hidden": True, "section_id": "77", "chapters": []})
    raw = io.BytesIO()
    Image.new("RGB", (40, 60), "#cc3366").save(raw, "PNG")
    url = f"/courses/{course_id}/content-assistant"
    data = {"csrf": routes_content._csrf(professor_id, course_id), "hidden": "true",
            # A request that would otherwise go to the Gradebook reader: the picture keeps it here.
            "prompt": "Gradebook: create a label introducing me with my photo in Week 3"}
    sent = client.post(url + "/propose", data=data, files={"picture": ("Mi Foto.png", raw.getvalue(), "image/png")})
    assert sent.status_code == 200
    draft = wait(settings.owner_email)
    assert seen[0]["attached_picture"] == {"attached": True, "shape": "portrait"}
    assert draft["result"]["picture"]["name"] == "mi-foto.jpg"
    assert draft["result"]["proposal"]["actions"][0]["image"] is True
    assert "With your picture" in client.get(f"{url}/{draft['id']}").text
    thumbnail = client.get(f"{url}/{draft['id']}/picture")
    assert thumbnail.status_code == 200 and thumbnail.headers["content-type"] == "image/jpeg"
    assert thumbnail.headers["cache-control"].startswith("private")
    client.post(f"{url}/{draft['id']}/review", data={**data, "decision": "approve"})
    wait(settings.owner_email)
    action, kw = received[0]
    assert action.image and kw["picture"]["name"] == "mi-foto.jpg"
    assert kw["picture_blob"] == attachments.load(professor_id, kw["picture"])

    # Not a picture: the request fails with the reason, before Gemini is asked.
    seen.clear()
    client.post(url + "/propose", data=data, files={"picture": ("photo.png", b"not a picture", "image/png")})
    refused = wait(settings.owner_email, status="failed")
    assert "JPG, PNG, WebP or GIF" in refused["result"]["error"] and seen == []
    # A PDF in the picture field is a file, and a damaged one is refused the same way.
    client.post(url + "/propose", data=data, files={"picture": ("notes.pdf", b"%PDF-1.7", "application/pdf")})
    refused = wait(settings.owner_email, status="failed")
    assert "PDF could not be opened" in refused["result"]["error"] and seen == []


def test_preview_approval_and_followup_quiz(pilot):
    client, engine, (professor_id, course_id, prod_id), writes, _ = pilot
    url = f"/courses/{course_id}/content-assistant"
    data = {"csrf": routes_content._csrf(professor_id, course_id), "hidden": True}
    assert client.get(f"/courses/{course_id}/workspace/content").status_code == 200
    assert client.post(f"/courses/{prod_id}/content-assistant/propose", data={**data, "prompt": "Create abc"}).status_code == 403

    first = client.post(url + "/propose", data={**data, "prompt": "Create a new tab called abc"})
    assert first.status_code == 200
    draft = wait(settings.owner_email)
    assert not writes
    review_url = f"{url}/{draft['id']}/review"
    assert client.post(review_url, data={"csrf": "invalid", "decision": "approve"}).status_code == 403
    assert client.get(f"{url}/{draft['id']}").text.count('value="approve"') == 1
    assert client.post(review_url, data={**data, "decision": "approve"}).status_code == 200
    assert client.post(review_url, data={**data, "decision": "approve"}).status_code == 200
    done = wait(settings.owner_email)
    assert writes == [("section", "abc", True)]
    assert done["result"]["events"][-1]["event"] == "apply_verified"
    assert 'data-state="success"' in client.get(f"{url}/{draft['id']}").text

    client.post(url + "/propose", data={**data, "prompt": "Create a quiz in abc"})
    draft = wait(settings.owner_email)
    assert draft["result"]["proposal"]["actions"][0]["section"] == "abc"
    assert 'Hello' in client.get(f"{url}/{draft['id']}").text
    review_url = f"{url}/{draft['id']}/review"
    client.post(review_url, data={**data, "decision": "decline"})
    client.post(review_url, data={**data, "decision": "approve"})
    assert writes == [("section", "abc", True)]

    client.post(url + "/propose", data={**data, "prompt": "Create a quiz in abc"})
    draft = wait(settings.owner_email)
    client.post(f"{url}/{draft['id']}/review", data={**data, "decision": "approve"})
    done = wait(settings.owner_email)
    assert writes == [("section", "abc", True), ("quiz", "Greetings", True)]
    assert done["result"]["activity_sync"]["status"] == "synced"
    with Session(engine) as sess:
        activity = sess.exec(select(Activity).where(Activity.course_id == course_id)).one()
        assert activity.moodle_cmid == 456 and activity.partial_id is None


def test_activity_import_uses_saved_server_and_can_retry_after_a_timeout(pilot, monkeypatch):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    client, engine, (_, _, course_id), _, _ = pilot
    calls = []
    identity = object()
    monkeypatch.setattr(activitysync, "resolve_for_professor", lambda _: identity)

    def read(remote_id, **options):
        assert str(remote_id) == "162"
        assert options["identity"] is identity and options["prefer_native"]
        calls.append(options["direct_host"])
        if len(calls) == 1:
            raise BrowserTimeout("https://example.invalid/private?session=hidden")
        return {"idc": remote_id, "moodle_host": "virtual3.uach.mx",
                "tabs": [{"section": 1, "label": "Unit 1", "hidden": False}],
                "sections": [{"section": 1, "name": "Unit 1", "hidden": False, "activities": [
                    {"cmid": "456", "modname": "quiz", "name": "Greetings", "hidden": False},
                ]}]}

    monkeypatch.setattr(activitysync, "read_course_structure", read)
    url = f"/courses/{course_id}/activities/import"
    assert client.post(url).status_code == 200
    failed = wait(settings.owner_email, status="failed", kind=routes_course.ACTIVITY_IMPORT)
    assert failed["result"]["diagnostics_error_code"] == "moodle_inventory_timeout"
    assert "timed out" in failed["result"]["error"] and "session=hidden" not in json.dumps(failed["result"])
    assert "HX-Trigger-After-Swap" not in client.get(f"/work/{failed['id']}").headers
    with Session(engine) as sess:
        assert not sess.exec(select(Activity).where(Activity.course_id == course_id)).all()

    assert client.post(url).status_code == 200
    done = wait(settings.owner_email, kind=routes_course.ACTIVITY_IMPORT)
    assert done["result"]["created"] == 1
    progress = client.get(f"/work/{done['id']}")
    assert progress.headers["HX-Trigger-After-Swap"] == f"musai-activities-synced-{course_id}"
    page = client.get(f"/courses/{course_id}/activities")
    assert "Greetings" in page.text
    assert f'hx-trigger="musai-activities-synced-{course_id} from:body"' in page.text
    assert calls == ["virtual3.uach.mx", "virtual3.uach.mx"]
    with Session(engine) as sess:
        assert sess.exec(select(Activity).where(Activity.course_id == course_id)).one().moodle_cmid == 456


def test_failed_local_sync_can_retry_without_reapplying_content(pilot, monkeypatch):
    client, engine, (professor_id, course_id, other_course), writes, _ = pilot
    read_editor = routes_content.snapshot_from_editor
    editor = []

    def fail_after_save(site):
        editor.append(site)
        raise MoodleSourceError("Inventory temporarily unavailable")

    monkeypatch.setattr(routes_content, "snapshot_from_editor", fail_after_save)
    url = f"/courses/{course_id}/content-assistant"
    data = {"csrf": routes_content._csrf(professor_id, course_id), "hidden": True, "auto_approve": True}
    client.post(url + "/propose", data={**data, "prompt": "Create a new tab called abc"})
    wait(settings.owner_email)
    client.post(url + "/propose", data={**data, "prompt": "Create a quiz in abc"})
    saved = wait(settings.owner_email)
    pending = saved["result"]["activity_sync"]
    assert saved["result"]["ok"] and pending["status"] == "pending" and pending["required_ids"] == ["456"]
    assert "Retry sync" in client.get(f"{url}/{saved['id']}").text
    with Session(engine) as sess:
        assert not sess.exec(select(Activity).where(Activity.course_id == course_id)).all()

    assert client.post(f"/courses/{other_course}/activities/import",
                       data={"retry_job_id": saved["id"]}).status_code == 404
    monkeypatch.setattr(activitysync, "read", lambda *args, **kw: read_editor(editor[-1]))
    assert client.post(f"/courses/{course_id}/activities/import",
                       data={"retry_job_id": saved["id"]}).status_code == 200
    sync = wait(settings.owner_email, kind=routes_course.ACTIVITY_IMPORT)
    assert sync["result"]["created"] == 1
    assert jobs.get(saved["id"], owner=settings.owner_email)["result"]["activity_sync"]["status"] == "synced"
    assert "Activities synced" in client.get(f"{url}/{saved['id']}").text
    assert writes == [("section", "abc", True), ("quiz", "Greetings", True)]


def test_preferences_persist_and_auto_approval_is_limited(pilot):
    client, engine, (professor_id, course_id, _), writes, _ = pilot
    url = f"/courses/{course_id}/content-assistant"
    data = {"csrf": routes_content._csrf(professor_id, course_id), "auto_approve": True}
    assert client.post(url + "/preferences", data=data).status_code == 204
    with Session(engine) as sess:
        record = sess.get(ProfessorContentPreferences, professor_id)
        assert not record.hidden and record.auto_approve

    client.post(url + "/propose", data={**data, "prompt": "Create a new tab called abc"})
    assert not wait(settings.owner_email)["result"].get("decision")
    assert not writes
    client.post(url + "/propose", data={**data, "hidden": True, "prompt": "Create a new tab called abc"})
    assert wait(settings.owner_email)["result"]["decision"] == "auto"
    assert writes == [("section", "abc", True)]

    plan = content_agent.validated(json.dumps({"message": "Ready", "actions": [
        {"kind": "format", "format": "weeks"},
    ]}), SNAPSHOT, hidden=True)
    assert not content_agent.eligible_for_auto_approval(plan, hidden=True)


@pytest.mark.parametrize("interruption", [None, "before_save", "after_save", "restart", "pause"])
def test_two_tabs_with_activities_report_and_continue_from_verified_steps(pilot, monkeypatch, interruption):
    """Also task 10: "restart" is a job a restart cut off right after Moodle saved a tab; "pause"
    is the professor's Pause, which stops between steps."""
    client, engine, (professor_id, course_id, _), writes, snapshot = pilot
    job_ids = []
    snapshot["introduction_authoring"] = True
    actions = []
    for tab in ("Week 1 practice", "Week 2 practice"):
        actions.extend([
            {"kind": "section", "name": tab},
            {"kind": "forum", "name": "Discussion", "section": tab, "closes": "2027-01-26T23:59",
             "description": "Post two examples and reply to a classmate.",
             "criteria": [{"criterion": "Two examples", "points": 60}, {"criterion": "Reply", "points": 40}]},
            {**QUIZ, "section": tab},
        ])

    class Moodle:
        interrupted = False
        kinds = {}

        def snapshot(self):
            return deepcopy(snapshot)

        def state(self):
            return {"section": [{"id": item["id"], "title": item["name"], "visible": item["visible"],
                                 "number": item["number"], "cmlist": list(item["modules"])}
                                for item in snapshot["sections"]],
                    "cm": [{"id": cmid, "module": self.kinds.get(cmid, ("page", "Existing"))[0],
                            "name": self.kinds.get(cmid, ("page", "Existing"))[1], "sectionid": item["id"],
                            "visible": False} for item in snapshot["sections"] for cmid in item["modules"]]}

        def section(self, name, *, hidden, progress):
            if name == "Week 2 practice" and interruption == "pause" and not self.interrupted:
                self.interrupted = True
                routes_content._pausing.add(job_ids[0])
            fail = name == "Week 2 practice" and interruption not in (None, "pause") and not self.interrupted
            if fail:
                self.interrupted = True
                if interruption == "before_save":
                    raise MoodleSourceError("Connection dropped before Moodle saved the tab.")
            value = str(120 + len(snapshot["sections"]))
            snapshot["sections"].append({"id": value, "name": name, "visible": not hidden,
                                         "number": len(snapshot["sections"]) + 1, "modules": []})
            writes.append(("section", name, value))
            if fail:
                raise MoodleSourceError("Connection dropped before Moodle confirmed the tab.")
            return {"id": value, "name": name, "hidden": hidden}

        def activity(self, action, *, hidden):
            assert hidden
            section = next(item for item in snapshot["sections"] if item["id"] == action.section_id)
            assert section["name"] == action.section
            value = str(800 + len(writes))
            section["modules"].append(value)
            self.kinds[value] = ({"forum": "forum", "quiz": "quiz"}[action.kind], action.name)
            writes.append((action.kind, action.name, action.section_id))
            if action.kind == "quiz":
                snapshot["quizzes"].append({"id": value, "section": action.section_id, "name": action.name})
            return {"id": value, "name": action.name, "section_id": action.section_id, "hidden": hidden}

        def quiz(self, action, *, hidden, progress):
            return self.activity(action, hidden=hidden)

    site = Moodle()

    @contextmanager
    def connect(idc, _, *, host="capacitacion.uach.mx"):
        assert idc == 162
        yield site

    planning_calls = []

    def generate(**kwargs):
        contents = json.loads(kwargs["contents"])
        assert contents["hidden_batch_authoring"]
        planning_calls.append(contents["professor_request"])
        return gemini.AiResult(ok=True, text=json.dumps({"message": "Ready", "actions": actions}))

    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    monkeypatch.setattr(content_lesson, "resource", lambda site, action, *, hidden, progress:
                        site.activity(action, hidden=hidden))

    url = f"/courses/{course_id}/content-assistant"
    csrf = routes_content._csrf(professor_id, course_id)
    client.post(f"{url}/propose", data={"csrf": csrf, "hidden": True, "auto_approve": True,
                                       "prompt": "Create two hidden practice tabs, each with a forum and a quiz."})
    draft = wait(settings.owner_email)
    job_ids.append(draft["id"])
    status_url = f"{url}/{draft['id']}"
    preview = client.get(status_url).text
    assert preview.count('data-step-state="planned"') == 6
    assert 'class="content-run-details" data-content-workflow>' in preview
    assert 'value="approve"' in preview
    assert not writes

    client.post(f"{status_url}/review", data={"csrf": csrf, "decision": "approve"})
    applied = wait(settings.owner_email, status="failed" if interruption else "done")
    steps = client.get(status_url).text
    if interruption == "pause":
        assert applied["result"]["paused"] and len(applied["result"]["completed"]) == 4
        assert 'data-state="paused"' in steps and "4 of 6 steps verified in Moodle" in steps
        assert 'value="continue"' in steps
        client.post(f"{status_url}/review", data={"csrf": csrf, "decision": "continue"})
        applied = wait(settings.owner_email, status="done")
        steps = client.get(status_url).text
        assert applied["result"]["paused"] is False and 'data-state="success"' in steps
    elif interruption:
        assert len(applied["result"]["completed"]) == 3
        assert steps.count('data-step-state="verified"') == 3
        assert steps.count('data-step-state="check"') == 1
        assert steps.count('data-step-state="blocked"') == 2
        assert "3 of 6 steps verified" in steps
        assert 'value="continue"' in steps
        before_continue = writes.copy()
        if interruption == "restart":
            with Session(engine) as sess:
                row = sess.get(JobRequest, applied["id"])
                result = json.loads(row.result_json)
                result.update(ok=None, error=None, last_progress_at="2000-01-01T00:00:00Z")
                row.status, row.finished_at, row.result_json = "running", None, json.dumps(result)
                sess.commit()
            cut_off = client.get(status_url).text
            assert "MUS+AI restarted during this request" in cut_off and 'value="continue"' in cut_off
        client.post(f"{status_url}/review", data={"csrf": csrf, "decision": "continue"})
        applied = wait(settings.owner_email, status="done")
        steps = client.get(status_url).text
        if interruption in ("after_save", "restart"):
            # Task 10: the tab Moodle saved before the connection dropped is found and adopted,
            # never made twice.
            assert writes[:len(before_continue)] == before_continue
            assert applied["result"]["completed"][3]["adopted"] is True

    assert len(planning_calls) == 1
    assert [item[0] for item in writes] == ["section", "forum", "quiz", "section", "forum", "quiz"]
    assert [item[2] for item in writes] == ["120", "120", "120", "121", "121", "121"]
    assert steps.count('data-step-state="verified"') == 6
    assert "6 of 6 steps verified" in steps


def test_changed_course_requires_a_new_proposal(pilot):
    client, _, (professor_id, course_id, _), writes, current = pilot
    url = f"/courses/{course_id}/content-assistant"
    data = {"csrf": routes_content._csrf(professor_id, course_id), "hidden": True}
    client.post(url + "/propose", data={**data, "prompt": "Create a new tab called abc"})
    draft = wait(settings.owner_email)
    current["format"] = "topics"
    client.post(f"{url}/{draft['id']}/review", data={**data, "decision": "approve"})
    result = wait(settings.owner_email, status="failed")["result"]
    assert "changed" in result["error"]
    assert result["events"][-1]["event"] == "apply_failed"
    assert 'data-state="error"' in client.get(f"{url}/{draft['id']}").text
    assert not writes


@pytest.mark.parametrize(("field", "expected", "saved", "matches"), [
    ("questiontext[text]", "<p>It&#x27;s on Moodle.</p>", "<p>It's on Moodle.</p>", True),
    ("answer[0][text]", "<p>&quot;Hello&quot; &amp; goodbye.</p>", '<p>"Hello" &#38; goodbye.</p>', True),
    ("answer[0][text]", "<p>&lt;em&gt;Hello&lt;/em&gt;</p>", "<p><em>Hello</em></p>", False),
    ("answer[1][text]", "<p>One</p>", "<p>Two</p>", False),
    ("fraction[1]", "1.0", "1.0000000", True),
    ("fraction[1]", "1.0", "0.0", False),
    ("shuffleanswers", "1", "0", False),
])
def test_moodle_question_readback_accepts_encoding_changes_only(field, expected, saved, matches):
    assert content_moodle.question_field_matches(field, expected, saved) is matches


def authoring_snapshot():
    # A real snapshot with the pilot tab always has editing on (`ContentMoodle.snapshot`).
    return {**deepcopy(SNAPSHOT), "pilot": True, "introduction_authoring": True, "sections": [
        {"id": "8901", "name": "abc", "number": 5, "visible": False, "modules": ["11", "12"]},
        {"id": "8902", "name": "Elsewhere", "number": 6, "visible": False, "modules": ["13"]},
    ], "quizzes": [
        {"id": "11", "name": "First quiz", "section": "8901"},
        {"id": "12", "name": "Second quiz", "section": "8901"},
        {"id": "13", "name": "Outside quiz", "section": "8902"},
    ]}


def parse(action, snapshot=None):
    return content_agent.validated(json.dumps({"message": "Ready", "actions": [action]}),
                                   snapshot or authoring_snapshot(), hidden=True)


def test_mixed_quiz_produces_type_specific_moodle_fields():
    questions = [
        {"type": "truefalse", "text": "Hello is a greeting.", "truth": True},
        {"type": "match", "text": "Match each greeting to the time.", "pairs": [
            {"left": "Good morning", "right": "08:00"}, {"left": "Good afternoon", "right": "14:00"},
            {"left": "Good evening", "right": "20:00"},
        ]},
        {"type": "shortanswer", "text": "Give one informal greeting.", "choices": ["Hi", "Hey"]},
        {"type": "essay", "text": "Write a short introduction."},
        {"type": "multichoice", **QUIZ["questions"][0]},
        {"type": "ddwtos", "text": "I [[1]] a student and they [[2]] teachers.", "choices": ["am", "are", "is"]},
    ]
    action = {"kind": "quiz", "name": "Mixed quiz", "section": "section:8901", "questions": questions}
    plan = parse(action)
    fields = [content_moodle.question_fields(question, index, True)
              for index, question in enumerate(plan.actions[0].questions, 1)]
    assert fields[0]["correctanswer"] == "1"
    assert fields[1]["subquestions[0][text]"] == "<p>Good morning</p>" and fields[1]["subanswers[0]"] == "08:00"
    assert fields[2]["answer[1]"] == "Hey" and fields[2]["fraction[1]"] == "1.0"
    assert fields[3]["responseformat"] == "plain" and fields[3]["attachments"] == "0"
    assert fields[4]["shuffleanswers"] == "1" and fields[4]["fraction[0]"] == "1.0"
    # Drag and drop into text: one group, the gap's number names its word, extra words after them.
    assert fields[5]["name"] == "6. I ___ a student and they ___ teachers."
    assert fields[5]["questiontext[text]"] == "<p>I [[1]] a student and they [[2]] teachers.</p>"
    assert [fields[5][f"choices[{i}][answer]"] for i in range(3)] == ["am", "are", "is"]
    assert {fields[5][f"choices[{i}][choicegroup]"] for i in range(3)} == {"1"} and fields[5]["shuffleanswers"] == "1"
    # The owner's pilot core (December 21, 2026): the same mixed quiz in any tab, not only the test tab.
    assert [q.type for q in parse({**action, "section": "section:8902"}).actions[0].questions] == [
        "truefalse", "match", "shortanswer", "essay", "multichoice", "ddwtos"]


@pytest.mark.parametrize(("refreshed_id", "allowed"), [("0", True), ("900001", False)])
def test_matching_form_can_add_rows_only_to_an_unsaved_question(monkeypatch, refreshed_id, allowed):
    base = "https://capacitacion.uach.mx"
    chooser_path = content_moodle.QUESTION_CHOOSER + "?cmid=9"
    page = SimpleNamespace(evaluate=lambda *_: {"links": [chooser_path], "classes": ["cmid-9", "course-162", "context-19"]})
    moodle = content_moodle.ContentMoodle(page, base, 162, "session-key")
    response = SimpleNamespace(text=lambda: "page")
    monkeypatch.setattr(moodle, "request", lambda *_: response)

    def form(path, expected, *, response=None):
        if path == chooser_path:
            return {"data": expected, "url": base + content_moodle.QUESTION_FORM, "method": "get"}
        row = {"subanswers[3]": None} if response else {}
        return {"data": {"id": refreshed_id if response else ""}, "buttons": {"addanswers": "Add rows"},
                "controls": {"category": ["21,19"], **row}}

    monkeypatch.setattr(moodle, "form", form)
    monkeypatch.setattr(moodle, "submit", lambda *_, **__: response)
    if allowed:
        refreshed, _ = moodle.question_form("9", "match", need_rows=4)
        assert refreshed["data"]["id"] == "0"
    else:
        with pytest.raises(RuntimeError, match="new question"):
            moodle.question_form("9", "match", need_rows=4)


def test_a_drag_and_drop_form_gets_a_row_for_every_word(monkeypatch):
    """Moodle's `ddwtos` form names its rows `choices[n][answer]`: more rows are added when the words need them."""
    base = "https://capacitacion.uach.mx"
    chooser_path = content_moodle.QUESTION_CHOOSER + "?cmid=9"
    page = SimpleNamespace(evaluate=lambda *_: {"links": [chooser_path], "classes": ["cmid-9", "course-162", "context-19"]})
    moodle = content_moodle.ContentMoodle(page, base, 162, "session-key")
    response = SimpleNamespace(text=lambda: "page")
    monkeypatch.setattr(moodle, "request", lambda *_: response)
    asked = []

    def form(path, expected, *, response=None):
        if path == chooser_path:
            return {"data": expected, "url": base + content_moodle.QUESTION_FORM, "method": "get"}
        rows = {f"choices[{i}][answer]": None for i in range(9 if response else 6)}
        return {"data": {"id": "0" if response else ""}, "buttons": {"addanswers": "Blanks for 3 more choices"},
                "controls": {"category": ["21,19"], **rows}}

    monkeypatch.setattr(moodle, "form", form)
    monkeypatch.setattr(moodle, "submit", lambda *args, **kwargs: asked.append(args[-1]) or response)
    refreshed, _ = moodle.question_form("9", "ddwtos", need_rows=8)
    assert asked == ["addanswers"] and "choices[7][answer]" in refreshed["controls"]
    asked.clear()
    moodle.question_form("9", "ddwtos", need_rows=6)  # six rows are there already
    assert asked == []


def test_move_edit_and_dates_bind_exact_moodle_targets():
    move = parse({"kind": "move_quiz", "target": "quiz:12", "before": "quiz:11"})
    assert [item["id"] for item in move.actions[0].affected] == ["12", "11"]
    assert not content_agent.eligible_for_auto_approval(move, hidden=True)
    with pytest.raises(content_agent.ReviewError, match="destination"):
        parse({"kind": "move_quiz", "target": "quiz:11", "before": "quiz:13"})
    dates = parse({"kind": "edit_quiz", "target": "section:8901", "opens": "2027-07-01T09:30",
                   "closes": "2027-07-01T18:00", "limit_minutes": 45})
    assert [item["id"] for item in dates.actions[0].affected] == ["11", "12"]
    assert content_agent.validated(dates.model_dump_json(), authoring_snapshot(), hidden=True) == dates
    assert not content_agent.eligible_for_auto_approval(dates, hidden=True)
    outside = parse({"kind": "edit_quiz", "target": "quiz:13", "section": "section:8902",
                     "limit_minutes": 45, "attempts": 1})
    assert [item["id"] for item in outside.actions[0].affected] == ["13"]
    assert outside.actions[0].section == "Elsewhere"
    assert parse(outside.actions[0].model_dump(mode="json")) == outside
    with pytest.raises(content_agent.ReviewError):
        parse({"kind": "edit_quiz", "target": "quiz:13", "section": "section:8901", "limit_minutes": 45})
    # The owner's pilot core (December 21, 2026): quizzes in any tab can be renamed, moved, extended, removed.
    renamed = parse({"kind": "edit_quiz", "target": "quiz:13", "name": "Renamed outside the pilot"}).actions[0]
    assert (renamed.affected, renamed.section_id) == ([{"id": "13", "name": "Outside quiz"}], "8902")
    with pytest.raises(content_agent.ReviewError, match="already has a quiz with that name"):
        parse({"kind": "edit_quiz", "target": "quiz:11", "name": "Second quiz"})
    with pytest.raises(content_agent.ReviewError, match="Editing isn't turned on"):
        parse({"kind": "edit_quiz", "target": "quiz:13", "name": "Renamed"},
              {**authoring_snapshot(), "introduction_authoring": False})
    tab = parse({"kind": "rename_tab", "target": "section:8902", "name": "Unit 2"}).actions[0]
    assert tab.affected == [{"id": "8902", "name": "Elsewhere"}] and tab.section_id == "8902"
    with pytest.raises(content_agent.ReviewError, match="Another tab already has that name"):
        parse({"kind": "rename_tab", "target": "section:8902", "name": "abc"})
    added = parse({"kind": "edit_quiz", "target": "quiz:13", "questions": [
        {"type": "ddwtos", "text": "We [[1]] here.", "choices": ["are", "is"]}]}).actions[0]
    assert added.section_id == "8902" and added.questions[0].type == "ddwtos"
    removal = parse({"kind": "remove_quiz", "target": "quiz:13"}).actions[0]
    assert removal.affected == [{"id": "13", "name": "Outside quiz"}]


def test_editing_a_quiz_only_sends_the_requested_date_fields():
    action = parse({"kind": "edit_quiz", "target": "quiz:11", "opens": "2027-07-01T09:30"}).actions[0]
    controls = {f"timeopen[{part}]": [value] for part, value in
                zip(("year", "month", "day", "hour", "minute"), ("2027", "07", "01", "09", "30"))}
    fields = content_moodle.timing_fields({"controls": controls}, action)
    assert fields == {"timeopen[enabled]": "1", **{key: values[0] for key, values in controls.items()}}


@pytest.mark.parametrize("format_name", ["topics", "weeks", "onetopic"])
def test_quiz_catalog_and_settings_without_pilot_tab(format_name):
    snapshot = {**authoring_snapshot(), "format": format_name, "pilot": False}
    snapshot["quizzes"][2]["name"] = "First quiz"
    payload = json.loads(content_agent.context(
        snapshot, subject="Biology", hidden=True, language="en", prompt="Set one attempt",
        moodle_space="aulas4.uach.mx", allow_authoring=False,
    ))
    assert payload["only_quiz_settings"] and payload["moodle_space"] == "aulas4.uach.mx"
    assert [q["ref"] for q in payload["quizzes"]] == ["quiz:11", "quiz:12", "quiz:13"]

    def validate(**action):
        return content_agent.validated(json.dumps({"message": "Ready", "actions": [action]}),
                                       snapshot, hidden=True, allow_authoring=False).actions[0]

    with pytest.raises(content_agent.ReviewError, match="unique quiz"):
        validate(kind="edit_quiz", target="First quiz", attempts=1)
    action = validate(kind="edit_quiz", target="First quiz", section="section:8902", attempts=0)
    assert action.affected == [{"id": "13", "name": "First quiz"}] and action.section_id == "8902"
    assert content_moodle.timing_fields({"controls": {"attempts": ["0", "1"]}}, action) == {"attempts": "0"}
    with pytest.raises(MoodleSourceError, match="requested number of attempts"):
        content_moodle.timing_fields({"controls": {"attempts": ["1"]}}, action)
    with pytest.raises(content_agent.ReviewError, match="only change a quiz's dates"):
        validate(kind="remove_quiz", target="quiz:13")


@pytest.mark.parametrize("changed", [None, "host", "settings"])
def test_owned_cloud_course_updates_one_quiz_with_approval(pilot, monkeypatch, changed):
    client, engine, (professor_id, _, course_id), _, _ = pilot
    monkeypatch.setattr(settings, "app_base_url", "https://musai.example")
    monkeypatch.setattr(settings, "course_authoring", False)  # the quiz-settings-only mode
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
        course.subject = "Biología II"
        course.moodle_fullname = "Biología II"
        sess.add(course)
        sess.commit()
    site_host = "virtual3.uach.mx"
    snapshot = {**authoring_snapshot(), "format": "weeks", "pilot": False}
    quiz = snapshot["quizzes"][2]
    controls = {"attempts": ["0", "1", "2"], "visible": ["0", "1"], "timelimit[number]": None,
                "timelimit[enabled]": None, "timelimit[timeunit]": ["60"], "coursecontentnotification": None}
    for prefix in ("timeopen", "timeclose"):
        controls[f"{prefix}[enabled]"] = None
        for part, values in {"year": ["2096"], "month": ["7"], "day": ["1", "2"],
                             "hour": ["9", "23"], "minute": ["0", "59"]}.items():
            controls[f"{prefix}[{part}]"] = values
    original = {"name": quiz["name"], "attempts": "0", "visible": "0", "timeopen[enabled]": "0",
                "timeclose[enabled]": "0", "timelimit[enabled]": "0"}
    saved = dict(original)
    writes = []
    connections = []

    class Moodle(content_moodle.ContentMoodle):
        def snapshot(self):
            return deepcopy(snapshot)

        def quiz_tab(self, section_id):
            assert section_id == "8902"
            return snapshot["sections"][1], {"13": {"name": quiz["name"]}}

        def form(self, path, expected):
            assert path == "/course/modedit.php?update=13"
            assert expected == {"course": "162", "modulename": "quiz", "update": "13", "section": "6"}
            return {"controls": controls, "data": dict(saved)}

        def submit(self, path, form, fields, button):
            assert path == "/course/modedit.php" and button == "submitbutton"
            assert form["data"] == original and "visible" not in fields and "name" not in fields
            writes.append(dict(fields))
            saved.update(fields)

    @contextmanager
    def connect(idc, identity, *, host):
        connections.append(host)
        assert idc == 162 and host == site_host
        yield Moodle(None, f"https://{host}", idc, "fixture")

    def generate(**kwargs):
        payload = json.loads(kwargs["contents"])
        assert payload["moodle_space"] == site_host and payload["only_quiz_settings"]
        return gemini.AiResult(ok=True, text=json.dumps({"message": "Ready", "actions": [
            {"kind": "edit_quiz", "target": "quiz:13", "section": "section:8902", "attempts": 1,
             "opens": "2096-07-01T09:00", "closes": "2096-07-02T23:59", "limit_minutes": 10},
        ]}))

    monkeypatch.setattr(content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    csrf = routes_content._csrf(professor_id, course_id)
    url = f"/courses/{course_id}/content-assistant"
    response = client.post(f"{url}/propose", data={"csrf": csrf, "prompt": "Schedule Outside quiz and allow one attempt",
                                                   "auto_approve": "true"}, follow_redirects=False)
    assert response.status_code == 303
    draft = wait(settings.owner_email)
    assert draft["result"]["moodle_host"] == site_host and draft["result"]["settings_version"]
    assert writes == [] and "decision" not in draft["result"]
    preview = client.get(f"{url}/{draft['id']}").text
    assert "Attempts allowed: 1" in preview and "Time limit: 10 minutes" in preview and "Monday, July 2, 2096, 23:59" in preview
    if changed == "host":
        with Session(engine) as sess:
            course = sess.get(Course, course_id)
            course.moodle_server = "aulas4"
            sess.add(course)
            sess.commit()
    elif changed == "settings":
        saved["attempts"] = "2"
    approve = client.post(f"{url}/{draft['id']}/review", data={"csrf": csrf, "decision": "approve"},
                          follow_redirects=False)
    assert approve.status_code == 303
    if changed:
        refused = wait(settings.owner_email, status="failed")
        message = "course or space changed" if changed == "host" else "settings changed after the preview"
        assert message in refused["result"]["error"]
        assert writes == []
        assert connections == [site_host] * (1 if changed == "host" else 2)
    else:
        completed = wait(settings.owner_email)
        assert completed["result"]["completed"][0]["id"] == "13"
        assert len(writes) == 1 and saved["attempts"] == "1" and saved["visible"] == "0"
        assert saved["timelimit[number]"] == "10"
        assert f"https://{site_host}/mod/quiz/view.php?id=13" in client.get(f"{url}/{draft['id']}").text


def lesson_actions():
    intro = {"section": "Introduction", "description": "Example text.\n\nTry it with a partner."}
    criteria = [{"criterion": "Complete the introduction", "points": 60},
                {"criterion": "Use a suitable greeting", "points": 40}]
    return [
        {"kind": "section", "name": "Introduction", "first": True},
        {**intro, "kind": "label", "name": "Meet your professor", "image": True,
         "image_alt": "Photo of Professor Ana López"},
        {**intro, "kind": "forum", "name": "Introduce yourself - forum", "closes": "2027-02-08T20:00", "criteria": criteria},
        {**intro, "kind": "book", "name": "How to introduce yourself", "chapters": [
            {"title": "A model", "body": "Hi! I’m Rosa."}, {"title": "Practise", "body": "Try it with a partner."},
        ]},
        {**intro, "kind": "assignment", "name": "Write your introduction", "opens": "2027-02-08T09:00",
         "closes": "2027-02-10T23:59", "criteria": criteria},
        {**intro, "kind": "choice", "name": "Confidence check", "options": ["One more example", "Ready to try"]},
    ]


def test_homework_opens_at_once_and_takes_text_voice_and_files_unless_a_date_is_asked_for():
    from musai.coursebuild import content_lesson

    snapshot = {**authoring_snapshot(), "introduction_authoring": True}
    homework, forum = lesson_actions()[4], lesson_actions()[2]
    tab = snapshot["sections"][0]["name"]

    def plan(action):
        return content_agent.validated(json.dumps({"message": "Ready", "actions": [{**action, "section": tab}]}),
                                       snapshot, hidden=True).actions[0]

    # Gemini leaves out every date nobody asked for, so this must not cost a second request.
    action = plan({**homework, "opens": ""})
    assert action.opens is None and action.closes and plan(homework).opens
    parts = {"day": range(1, 32), "month": range(1, 13), "year": range(2026, 2029), "hour": range(24), "minute": range(60)}
    dates = {f"duedate[{part}]": [str(n) for n in numbers] for part, numbers in parts.items()}
    fields = content_lesson.resource_fields({"controls": dates}, action, "<p>Talk about your city.</p>")
    assert fields["allowsubmissionsfromdate[enabled]"] == "0" and fields["duedate[enabled]"] == "1"
    assert fields["assignsubmission_onlinetext_enabled"] == fields["assignsubmission_file_enabled"] == "1"
    with pytest.raises(content_agent.InvalidProposal):
        plan({**forum, "opens": "2027-02-01T08:00"})


PICTURE = {"sha256": "a" * 64, "name": "ana-lopez.jpg", "mime": "image/jpeg", "width": 800, "height": 1000,
           "bytes": 1234}


def test_introduction_lesson_is_one_manual_proposal_bound_to_the_new_tab():
    snapshot = {**authoring_snapshot(), "introduction_authoring": True}
    actions = lesson_actions()
    plan = content_agent.validated(json.dumps({"message": "Ready", "actions": actions}), snapshot, hidden=True,
                                   picture=PICTURE)
    # Created, filled, and moved in front of the other tabs; never by showing the general section above them.
    assert [a.kind for a in plan.actions] == ["section", "label", "forum", "book", "assignment", "choice", "move_tab"]
    assert plan.actions[-1].before == "section:8901" and plan.actions[-1].affected[0]["name"] == "Introduction"
    assert not any(a.first for a in plan.actions)
    assert all(a.section == "Introduction" and a.section_id is None for a in plan.actions[1:-1])
    assert [a.image for a in plan.actions] == [False, True, False, False, False, False, False]
    assert not content_agent.eligible_for_auto_approval(plan, hidden=True)
    assert content_agent.validated(plan.model_dump_json(), snapshot, hidden=True, picture=PICTURE) == plan
    with pytest.raises(content_agent.ReviewError, match="Editing isn't turned on"):
        content_agent.validated(plan.model_dump_json(), {**snapshot, "introduction_authoring": False}, hidden=True,
                                picture=PICTURE)
    # Any tab, any course with editing on: the introduction is no longer tied to the pilot.
    def intro_in(tab):
        return content_agent.validated(json.dumps({"message": "Ready", "actions": [{**actions[1], "section": tab}]}),
                                       snapshot, hidden=True, picture=PICTURE)

    first, later = intro_in("abc"), intro_in("Elsewhere")
    assert first.actions[0].section_id == "8901" and first.actions[0].image and first.notes == []
    assert later.actions[0].section_id == "8902" and later.notes == [content_agent.FIRST_TAB_TIP]
    assert plan.notes == []  # a new Introduction tab placed first
    assert parse({**actions[2], "section": "abc"}, snapshot).actions[0].section_id == "8901"
    with pytest.raises(content_agent.ReviewError, match="Editing isn't turned on"):
        parse({**actions[2], "section": "abc"}, {**snapshot, "introduction_authoring": False})
    # Any other tab is created and then moved to the front.
    assert [action.kind for action in parse({"kind": "section", "name": "Welcome", "first": True}, snapshot).actions] == [
        "section", "move_tab"]


def test_attached_picture_goes_in_exactly_one_resource():
    snapshot = {**authoring_snapshot(), "introduction_authoring": True}
    label = {"kind": "label", "name": "Welcome", "section": "abc", "description": "Hi, I'm Ana."}
    forum = {"kind": "forum", "name": "Say hello", "section": "abc", "description": "Introduce yourself."}

    def plan(*items, picture=PICTURE):
        return content_agent.validated(json.dumps({"message": "Ready", "actions": list(items)}), snapshot,
                                       hidden=True, picture=picture)

    # Gemini forgot the flag: one candidate gets it; two need the professor to say which.
    assert plan(label).actions[0].image
    with pytest.raises(content_agent.ReviewError, match="Say which item"):
        plan(label, forum)
    assert [a.image for a in plan({**label, "image": True}, {**forum, "image": True}).actions] == [True, False]
    with pytest.raises(content_agent.ReviewError, match="no picture attached"):
        plan({**label, "image": True}, picture=None)
    with pytest.raises(content_agent.ReviewError, match="A picture can go in"):
        plan({"kind": "section", "name": "Week 9"})
    # On a tab the flag is dropped rather than refused.
    tab = content_agent.Action.model_validate({"kind": "section", "name": "Week 9", "image": True, "image_alt": "x"})
    assert not tab.image and tab.image_alt is None
    # A question back to the professor keeps the picture for the next turn.
    assert content_agent.validated(json.dumps({"message": "Which tab?", "actions": []}), snapshot,
                                   hidden=True, picture=PICTURE).actions == []
    context = json.loads(content_agent.context(snapshot, subject="English I", hidden=True, language="en",
                                               prompt="Use my photo", picture=PICTURE))
    assert context["attached_picture"] == {"attached": True, "shape": "portrait"}
    assert "a" * 64 not in json.dumps(context) and "ana-lopez" not in json.dumps(context)
    # Blank optional fields from Gemini mean "not set", except unlimited attempts on a quiz.
    forum = content_agent.Action.model_validate({"kind": "forum", "name": "Hi", "section": "abc", "description": "x",
                                                 "opens": "", "closes": "", "limit_minutes": 0, "attempts": 0})
    assert forum.opens is None and forum.closes is None and forum.limit_minutes is None and forum.attempts is None
    assert content_agent.Action.model_validate({**QUIZ, "attempts": 0}).attempts == 0


def test_attachments_strip_metadata_and_refuse_what_is_not_a_picture(tmp_path, monkeypatch):
    import io
    from PIL import Image
    from musai.coursebuild import attachments

    monkeypatch.setattr(attachments, "ROOT", tmp_path)
    photo = Image.new("RGB", (3000, 2000), "#3366cc")
    exif = Image.Exif()
    exif[0x8825] = {2: (25, 30, 0)}  # GPS latitude
    exif[0x0112] = 6  # rotated: should come out upright (portrait)
    raw = io.BytesIO()
    photo.save(raw, "JPEG", exif=exif)
    saved = attachments.save(7, "Foto Perfil Ñandú.JPG", raw.getvalue())
    assert saved["name"] == "foto-perfil-nandu.jpg" and saved["mime"] == "image/jpeg"
    assert (saved["width"], saved["height"]) == (1067, 1600)
    blob = attachments.load(7, saved)
    with Image.open(io.BytesIO(blob)) as cleaned:
        assert not cleaned.getexif()
    with pytest.raises(attachments.PictureRefused, match="JPG, PNG"):
        attachments.save(7, "notes.pdf", b"%PDF-1.7 not a picture")
    with pytest.raises(attachments.PictureRefused, match="empty"):
        attachments.save(7, "x.png", b"")
    with pytest.raises(attachments.PictureRefused, match="no longer available"):
        attachments.load(8, saved)


def test_resource_preview_escapes_ai_text_and_validates_rubric():
    actions = lesson_actions()
    intro = content_agent.Action.model_validate({**actions[1], "description": "Hello <script>f()</script> & welcome."})
    shown = {"url": "https://capacitacion.uach.mx/draftfile.php/1/user/draft/2/ana-lopez.jpg",
             "alt": content_lesson.picture_alt(intro), "width": 800, "height": 1000}
    html = content_lesson.render_description(intro, shown)
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert 'alt="Photo of Professor Ana López"' in html and 'width="800" height="1000"' in html
    assert "example.org" not in html and "Elena" not in html
    forum_with_photo = content_lesson.render_description(content_agent.Action.model_validate(actions[2]), shown)
    assert forum_with_photo.index("<img") < forum_with_photo.index("Example text.")
    forum = content_agent.Action.model_validate(actions[2])
    assert "60 points" in content_lesson.render_description(forum)
    with pytest.raises(content_agent.ReviewError):
        parse({**actions[2], "criteria": [{"criterion": "Reply", "points": 30}]},
              {**authoring_snapshot(), "introduction_authoring": True})


def test_forum_draft_disables_unrequested_completion_and_keeps_grading():
    forum = content_agent.Action.model_validate(lesson_actions()[2])
    controls = {f"duedate[{part}]": [value] for part, value in
                zip(("year", "month", "day", "hour", "minute"), ("2027", "2", "8", "20", "0"))}
    controls.update({"completion": None, "completionunlocked": None, "completionusegrade": None,
                     "completiongradeitemnumber": ["0", "1"], "completionpostsenabled": None})
    form = {"controls": controls}
    fields = content_lesson.resource_fields(form, forum, "<p>Forum instructions</p>")
    assert fields["completion"] == "0"
    assert fields["grade_forum[modgrade_type]"] == "point" and fields["grade_forum[modgrade_point]"] == "100"
    assert fields["duedate[enabled]"] == "1" and fields["duedate[hour]"] == "20"
    assert content_lesson.inactive_completion_fields(form) == {
        "completionusegrade", "completiongradeitemnumber", "completionpostsenabled",
    }


def test_resource_checks_the_approved_tab_id_before_opening_a_form():
    action = content_agent.Action.model_validate({
        **lesson_actions()[2], "section": "Week 2 practice", "section_id": "902",
    })
    moodle = SimpleNamespace(course_id="162", state=lambda: {"section": [
        {"id": 901, "title": "Introduction", "number": 1, "visible": False},
        {"id": 902, "title": "Week 2 practice", "number": 2, "visible": False},
    ], "cm": []})
    requested = []

    def request(path):
        requested.append(path)
        raise MoodleSourceError("Stop before writing")

    moodle.request = request
    with pytest.raises(MoodleSourceError, match="Stop before writing"):
        content_lesson.resource(moodle, action, hidden=True, progress=lambda _: None)
    assert requested == [f"{content_moodle.MODULE_FORM}?add=forum&course=162&section=2&return=0&sr=2"]
    action.section_id = "901"
    with pytest.raises(MoodleSourceError, match="approved tab"):
        content_lesson.resource(moodle, action, hidden=True, progress=lambda _: None)
    assert len(requested) == 1


def test_new_content_can_go_in_the_courses_general_section():
    """December 19, 2026: "create a colorful label introducing me in the General tab" was proposed for
    section 0 and then refused by the writer ("Moodle did not return the approved tab")."""
    action = content_agent.Action.model_validate({**lesson_actions()[2], "section": "General", "section_id": "900"})
    moodle = SimpleNamespace(course_id="165", authoring=True, state=lambda: {"section": [
        {"id": 900, "title": "General", "rawtitle": "", "number": 0, "visible": True},
        {"id": 901, "title": "Week 1", "number": 1, "visible": True},
    ], "cm": []})
    requested = []

    def request(path):
        requested.append(path)
        raise MoodleSourceError("Stop before writing")

    moodle.request = request
    with pytest.raises(MoodleSourceError, match="Stop before writing"):
        content_lesson.resource(moodle, action, hidden=False, progress=lambda _: None)
    assert requested == [f"{content_moodle.MODULE_FORM}?add=forum&course=165&section=0&return=0&sr=0"]


def test_picture_upload_uses_the_editor_picker_for_its_own_file_type():
    origin = "https://capacitacion.uach.mx"
    picker = {"defaultlicense": "allrightsreserved", "itemid": 555, "env": "editor", "client_id": "c1",
              "context": {"id": 77, "instanceid": "162"}, "accepted_types": [".gif", ".jpg", ".jpeg", ".png"],
              "repositories": {"4": {"type": "upload"}, "5": {"type": "recent"}}, "maxbytes": 2000000,
              "areamaxbytes": -1}
    page = SimpleNamespace(text=lambda: f"<script>M.init({json.dumps(picker)});</script>")
    blob = b"\xff\xd8 a cleaned jpeg"
    picture = {**PICTURE, "bytes": len(blob)}
    sent = []

    def request(path, method="GET", multipart=None):
        if method == "POST":
            sent.append(multipart)
            return SimpleNamespace(json=lambda: {"url": f"{origin}/draftfile.php/9/user/draft/555/ana-lopez.jpg"})
        return SimpleNamespace(body=lambda: blob)

    site = SimpleNamespace(course_id="162", origin=origin, key="sess", request=request, event=lambda *a, **k: None)
    url = content_lesson.upload_picture(site, page, {"data": {"introeditor[itemid]": "555"}}, picture, blob)
    assert url.endswith("/555/ana-lopez.jpg")
    assert sent[0]["accepted_types[]"] == ".jpg" and sent[0]["repo_id"] == "4"
    assert sent[0]["repo_upload_file"] == {"name": "ana-lopez.jpg", "mimeType": "image/jpeg", "buffer": blob}
    # A Moodle editor that does not take this file type refuses before uploading anything.
    picker["accepted_types"] = [".png"]
    with pytest.raises(MoodleSourceError, match="did not offer a picture upload"):
        content_lesson.upload_picture(site, page, {"data": {"introeditor[itemid]": "555"}}, picture, blob)
    assert len(sent) == 1


def test_quiz_removal_requires_two_separate_confirmations(pilot, monkeypatch):
    client, _, (professor_id, course_id, _), writes, current = pilot
    current.update(authoring_snapshot())
    plan = parse({"kind": "remove_quiz", "target": "quiz:12"})
    monkeypatch.setattr(routes_content.gemini, "generate",
                        lambda **_: gemini.AiResult(ok=True, text=plan.model_dump_json()))
    data = {"csrf": routes_content._csrf(professor_id, course_id), "hidden": True, "auto_approve": True}
    url = f"/courses/{course_id}/content-assistant"
    client.post(url + "/propose", data={**data, "prompt": "Remove Second quiz from abc"})
    draft = wait(settings.owner_email)
    assert not draft["result"].get("decision") and not writes
    review_url = f"{url}/{draft['id']}/review"
    assert client.post(review_url, data={**data, "decision": "confirm_remove"}).status_code == 409
    assert client.post(review_url, data={**data, "decision": "approve"}).status_code == 200
    assert client.post(review_url, data={**data, "decision": "approve"}).status_code == 200
    assert not writes
    review_page = client.get(f"{url}/{draft['id']}").text
    assert 'value="confirm_remove"' in review_page and 'value="approve"' not in review_page
    client.post(review_url, data={**data, "decision": "confirm_remove"})
    wait(settings.owner_email)
    client.post(review_url, data={**data, "decision": "confirm_remove"})
    assert writes == [("remove_quiz", "12")]


def test_the_chat_remembers_this_conversation_and_answers_in_place(pilot, monkeypatch):
    client, _, (professor_id, course_id, other_course), _, _ = pilot
    owner = settings.owner_email
    payloads = []
    replies = iter([
        {"message": "Here is a welcome tab.", "memo": "Proposed a Welcome tab.",
         "actions": [{"kind": "section", "name": "Welcome"}]},
        {"message": "Sure, which red?", "memo": "Asked which red the welcome label should use.", "actions": []},
        {"message": "Done thinking.", "memo": "Talked about the label colour.", "actions": []},
        {"message": "New topic.", "memo": "", "actions": []},
    ])

    def generate(**kwargs):
        payloads.append(json.loads(kwargs["contents"]))
        return gemini.AiResult(ok=True, text=json.dumps(next(replies)))

    monkeypatch.setattr(routes_content.gemini, "generate", generate)
    csrf = routes_content._csrf(professor_id, course_id)
    propose = f"/courses/{course_id}/content-assistant/propose"
    fragment = {"X-MUSAI-Fragment": "turn"}

    first = client.post(propose, data={"prompt": "Welcome my students", "csrf": csrf}, headers=fragment)
    first_id = wait(owner)["id"]
    # The chat posts with fetch and follows the redirect: it gets the new turn's card, not a page.
    assert first.headers["X-MUSAI-Turn"] == "1" and "<html" not in first.text
    assert 'id="content-proposal"' in first.text
    assert payloads[0]["conversation"] == []

    client.post(propose, data={"prompt": "Make that tab red", "csrf": csrf})
    wait(owner)
    memory = payloads[1]["conversation"]
    assert memory == [{"outcome": 'proposed, not yet approved: section "Welcome"',
                       "professor": "Welcome my students", "assistant": "Here is a welcome tab."}]

    client.post(propose, data={"prompt": "Crimson", "csrf": csrf})
    wait(owner)
    older, latest = payloads[2]["conversation"]
    assert older == {"outcome": 'proposed, not yet approved: section "Welcome"', "memo": "Proposed a Welcome tab."}
    assert latest["professor"] == "Make that tab red" and latest["outcome"] == "answered without changes"

    page = client.get(f"/courses/{course_id}/workspace/content")
    turns = [turn["params"]["prompt"] for turn in page.context["thread"]]
    assert turns == ["Welcome my students", "Make that tab red"]
    assert page.text.count("data-turn-id=") == 3 and "Not approved yet" in page.text

    client.post(propose, data={"prompt": "Something else", "csrf": csrf, "new_conversation": "true"})
    restarted = wait(owner)["id"]
    assert payloads[3]["conversation"] == []
    fresh = client.get(f"/courses/{course_id}/workspace/content")
    assert fresh.context["thread"] == [] and fresh.text.count("data-turn-id=") == 1

    # Older or other-course turns never join the conversation.
    with Session(routes_content.engine) as sess:
        sess.add(JobRequest(kind=routes_content.KIND, status="done", requested_by=owner,
                            params_json=json.dumps({"target": other_course, "prompt": "Other course"})))
        stale = sess.get(JobRequest, first_id)
        stale.created_at = datetime.utcnow() - timedelta(days=1)
        sess.add(stale)
        sess.commit()
    earlier = content_history.thread(owner, course_id, before_id=restarted)
    assert [turn["params"]["prompt"] for turn in earlier] == ["Make that tab red", "Crimson"]


def test_a_warm_course_goes_straight_to_gemini_and_a_write_drops_it(pilot, monkeypatch):
    from musai.coursebuild import content_snapshots

    client, _, (professor_id, course_id, _), writes, _ = pilot
    owner = settings.owner_email
    opened = []
    real_connect = routes_content.content_moodle.connect

    def counting(*args, **kwargs):
        opened.append(threading.current_thread().name)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(routes_content.content_moodle, "connect", counting)
    csrf = routes_content._csrf(professor_id, course_id)
    assistant = f"/courses/{course_id}/content-assistant"
    assert client.post(f"{assistant}/warm", data={"csrf": csrf}).status_code == 204
    assert client.post(f"{assistant}/warm", data={"csrf": "wrong"}).status_code == 403
    deadline = time.monotonic() + 5
    while content_snapshots.stats.get("warmed", 0) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert opened == ["musai-assistant-warm"]

    client.post(f"{assistant}/propose", data={"prompt": "Make a new tab called abc", "csrf": csrf})
    job = wait(owner)
    read = next(e for e in job["result"]["events"] if e["event"] == "moodle_snapshot_read")
    assert read["cached"] is True and len(opened) == 1  # no Moodle round trip before Gemini

    client.post(f"{assistant}/{job['id']}/review", data={"decision": "approve", "csrf": csrf})
    wait(owner)
    assert writes and len(opened) == 2  # approving always reads the live course
    # The fake Gemini proposes "abc" again: the fresh read sees the tab the approval just created.
    client.post(f"{assistant}/propose", data={"prompt": "Make a new tab called abc again", "csrf": csrf})
    job = wait(owner, status="failed")
    read = next(e for e in job["result"]["events"] if e["event"] == "moodle_snapshot_read")
    assert read["cached"] is False and len(opened) == 3  # the write dropped the copy
    assert job["result"]["error"] == "A tab with that name already exists. Choose a different name."


def test_repeated_titles_in_a_tab_are_numbered_instead_of_refused():
    """December 14: "two labels that both say my name" stopped with a title error the professor
    never chose. MUS+AI still tells items apart by title, so repeats get a number."""
    snapshot = {**authoring_snapshot(), "introduction_authoring": True,
                "activities": [{"id": "21", "name": "Ana López", "module": "label", "section": "8902"}]}
    colorful = {"kind": "label", "name": "Ana López", "section": "abc", "description": "Ana López",
                "background_color": "#FFE066", "text_color": "#3A0CA3", "accent_color": "#F72585"}
    black = {**colorful, "background_color": "#000000", "text_color": "#FFFFFF", "accent_color": "#FFFFFF"}
    forum = {"kind": "forum", "name": "Ana López", "section": "abc", "description": "Say hi"}

    def plan(*items):
        return content_agent.validated(json.dumps({"message": "Ready", "actions": list(items)}), snapshot, hidden=True)

    first = plan(colorful, black, forum)
    assert [a.name for a in first.actions] == ["Ana López", "Ana López (2)", "Ana López"]
    assert first.notes == [content_agent.TITLES_NUMBERED]
    # A label already in Moodle with that title counts too; other tabs do not.
    there = plan({**colorful, "section": "Elsewhere"}, {**black, "section": "Elsewhere"})
    assert [a.name for a in there.actions] == ["Ana López (2)", "Ana López (3)"]
    assert plan(colorful).notes == []
    # An existing quiz keeps its own clear refusal.
    quiz = {**QUIZ, "name": "First quiz", "section": "abc"}
    with pytest.raises(content_agent.ReviewError, match="already has a quiz with that name"):
        plan(quiz)


# ── "Earlier messages": the read-only history behind the chat (asked by Codex for 22C) ─────
def _turn(engine, owner, target, prompt, *, kind=routes_content.KIND, age=timedelta(0), **params):
    with Session(engine) as sess:
        row = JobRequest(kind=kind, status="done", requested_by=owner,
                         created_at=datetime.utcnow() - age,
                         params_json=json.dumps({"target": target, "prompt": prompt, **params}))
        sess.add(row)
        sess.commit()
        return row.id


def test_earlier_messages_page_back_oldest_first_and_stop_at_the_start(pilot):
    client, engine, (_, course_id, prod_id), _, _ = pilot
    owner = settings.owner_email
    ids = [_turn(engine, owner, course_id, f"Turn {n}", age=timedelta(days=3),
                 **({"new_conversation": True} if n == 5 else {})) for n in range(1, 24)]
    _turn(engine, owner, prod_id, "Other course")
    _turn(engine, "colleague@uach.mx", course_id, "Another professor")
    _turn(engine, owner, course_id, "Not a chat turn", kind="date_change")
    history = f"/courses/{course_id}/content-assistant/history"

    def page(before):
        response = client.get(history, params={"before": before})
        assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
        prompts = [turn["params"]["prompt"] for turn in response.context["turns"]]
        return response, prompts

    first, prompts = page(ids[-1] + 100)
    assert prompts == [f"Turn {n}" for n in range(14, 24)]
    assert first.headers["X-MUSAI-History-Before"] == str(ids[13])
    assert f'data-history-before="{ids[13]}"' in first.text
    assert first.text.count('class="chat-turn"') == 10 and "hx-trigger" not in first.text

    second, prompts = page(ids[13])
    assert prompts == [f"Turn {n}" for n in range(4, 14)]
    assert f'data-turn-id="{ids[4]}" data-new-conversation' in second.text

    last, prompts = page(ids[3])
    assert prompts == ["Turn 1", "Turn 2", "Turn 3"]
    assert last.headers["X-MUSAI-History-Before"] == "" and 'data-history-before=""' in last.text
    for text in (first.text, second.text, last.text):
        assert "Other course" not in text and "Another professor" not in text and "Not a chat turn" not in text


def test_earlier_messages_need_the_owner_and_a_real_cursor(pilot, sign_in):
    client, engine, (_, course_id, _), _, _ = pilot
    _turn(engine, settings.owner_email, course_id, "Mine")
    history = f"/courses/{course_id}/content-assistant/history"
    assert client.get(history, params={"before": 0}).status_code == 422
    newest = client.get(history)  # no cursor: start from the newest turn
    assert newest.status_code == 200 and [t["params"]["prompt"] for t in newest.context["turns"]] == ["Mine"]
    stranger = sign_in(TestClient(app), email="colleague@uach.mx", name="Colleague A")
    assert stranger.get(history, params={"before": 10_000}).status_code == 404
    signed_out = TestClient(app, follow_redirects=False)
    assert signed_out.get(history, params={"before": 10_000}).status_code in (303, 307, 401)


def test_the_first_page_carries_a_cursor_only_when_something_older_exists(pilot):
    client, engine, (_, course_id, _), _, _ = pilot
    owner = settings.owner_email
    workspace = f"/courses/{course_id}/workspace/content"
    assert client.get(workspace).context["history_before"] is None

    older = _turn(engine, owner, course_id, "Two days ago", age=timedelta(days=2))
    latest = _turn(engine, owner, course_id, "Yesterday", age=timedelta(days=1))
    # The newest turn is the page's current card; the 12-hour thread holds nothing older.
    page = client.get(workspace)
    assert page.context["content_job"]["id"] == latest and page.context["thread"] == []
    assert page.context["history_before"] == latest

    with Session(engine) as sess:
        assert content_history.history_before(sess, owner=owner, course_id=course_id, shown=[older]) is None
        assert content_history.history_before(sess, owner=owner, course_id=course_id, shown=[]) == latest + 1


def test_earlier_turns_say_which_attachments_are_still_stored(pilot, tmp_path, monkeypatch):
    from musai.coursebuild import attachments

    client, engine, (professor_id, course_id, _), _, _ = pilot
    monkeypatch.setattr(attachments, "ROOT", tmp_path / "assistant")
    kept, gone = "b" * 64, "c" * 64
    folder = tmp_path / "assistant" / str(professor_id)
    folder.mkdir(parents=True)
    (folder / f"{kept}.pdf").write_bytes(b"%PDF-1.4")
    documents = [{"sha256": kept, "ext": ".pdf", "name": "Kept.pdf", "mime": "application/pdf"},
                 {"sha256": gone, "ext": ".txt", "name": "Gone.txt", "mime": "text/plain"}]
    picture = {"sha256": "a" * 64, "mime": "image/png", "width": 4, "height": 4}
    turn = _turn(engine, settings.owner_email, course_id, "With files", age=timedelta(days=2),
                 documents=documents, picture=picture)
    response = client.get(f"/courses/{course_id}/content-assistant/history", params={"before": turn + 1})
    [shown] = response.context["turns"]
    assert shown["picture_available"] is False
    assert [document["available"] for document in shown["params"]["documents"]] == [True, False]
    assert "Kept.pdf" in response.text and "Gone.txt" in response.text


def test_a_switch_to_weekly_sections_keeps_the_course_end_date():
    """Moodle's weekly format recalculates the end date on save unless "automaticenddate" is off."""
    current = {"format": "onetopic", "sesskey": "k", "enddate[enabled]": "1", "enddate[day]": "18",
               "enddate[month]": "12", "enddate[year]": "2026", "coursedisplay": "0"}
    saved = {}

    class Fake(content_moodle.ContentMoodle):
        def __init__(self):
            self.events, self.course_id = [], "165"

        def course_form(self):
            return {"data": {**current, **saved}}

        def state(self):
            return {"section": [{"id": 1}], "cm": [{"id": 7}]}

        def form(self, path, expected, *, response=None, controls=()):
            return {"data": {**current, "format": "weeks"},
                    "controls": {"automaticenddate": None, "coursedisplay": ["0", "1"]}}

        def submit(self, path, form, changes, button, **kwargs):
            if button == "saveanddisplay":
                saved.update({"format": "weeks", **changes})
            return object()

        def event(self, event, **details):
            self.events.append((event, details))

    site = Fake()
    assert site.format("weeks") == {"format": "weeks"}
    assert saved["automaticenddate"] == "0" and saved["coursedisplay"] == "0"
    assert site.events == [("format_verified", {"previous": "onetopic", "format": "weeks"})]


def test_the_chat_remembers_which_format_a_change_replaced():
    from musai.coursebuild import content_history
    job = {"result": {"completed": [0], "proposal": {"actions": [{"kind": "format", "format": "onetopic"}]},
                      "events": [{"event": "format_verified", "previous": "weeks", "format": "onetopic"}]}}
    assert content_history.outcome(job) == 'applied in Moodle: format "onetopic" (was "weeks")'
    job["result"] = {"proposal": {"actions": [{"kind": "format", "format": "weeks"}]}}
    assert content_history.outcome(job) == 'proposed, not yet approved: format "weeks"'


def _own_course_site(authoring=True):
    """A professor's own course on virtual3, not the Capacitación pilot: one tab with two quizzes."""
    site = content_moodle.ContentMoodle(SimpleNamespace(), "https://virtual3.uach.mx", 9046, "key")
    site.authoring = authoring
    order = ["31", "32"]
    titles = {"501": "Unit 1"}
    calls = []
    site.state = lambda: {"section": [{"id": 501, "number": 1, "title": titles["501"], "rawtitle": titles["501"],
                                       "visible": True, "cmlist": list(order)}],
                          "cm": [{"id": int(cmid), "sectionid": 501, "module": "quiz", "name": f"Quiz {cmid}"}
                                 for cmid in order]}

    def ajax(name, **kwargs):
        calls.append((name, kwargs))
        if kwargs["action"] == "cm_move":
            order.remove(str(kwargs["ids"][0]))
            order.insert(order.index(str(kwargs["targetcmid"])), str(kwargs["ids"][0]))
        if kwargs["action"] == "cm_delete":
            order.remove(str(kwargs["ids"][0]))

    def form(path, target, **kwargs):
        return {"data": {"name": titles["501"]}, "controls": {}, "buttons": {}}

    def submit(path, form, fields, button, **kwargs):
        titles["501"] = fields["name"]

    site.ajax, site.form, site.submit = ajax, form, submit
    return site, calls


def test_quizzes_and_tabs_change_in_any_tab_of_an_own_course():
    """The owner's pilot core (December 21, 2026): no longer only the Capacitación test tab."""
    def action(**fields):
        return content_agent.Action(section_id="501", section="Unit 1", **fields)

    site, calls = _own_course_site()
    moved = site.change_existing(action(kind="move_quiz", target="quiz:32", before="quiz:31", affected=[
        {"id": "32", "name": "Quiz 32"}, {"id": "31", "name": "Quiz 31"}]), progress=lambda message: None)
    assert moved["before"] == "Quiz 31" and calls[-1][1]["targetsectionid"] == 501
    renamed = site.change_existing(action(kind="rename_tab", target="section:501", name="Unidad 1",
                                          affected=[{"id": "501", "name": "Unit 1"}]), progress=lambda message: None)
    assert renamed == {"id": "501", "name": "Unidad 1"}
    removed = site.change_existing(action(kind="remove_quiz", target="quiz:31", affected=[{"id": "31", "name": "Quiz 31"}]),
                                   progress=lambda message: None)
    assert removed["removed_id"] == "31"
    # A course without editing turned on refuses before any change.
    site, calls = _own_course_site(authoring=False)
    with pytest.raises(RuntimeError, match="not available in this course"):
        site.change_existing(action(kind="remove_quiz", target="quiz:31", affected=[{"id": "31", "name": "Quiz 31"}]),
                             progress=lambda message: None)
    assert calls == []


@pytest.mark.parametrize("kind", ["remove_quiz", "move_quiz"])
def test_a_quiz_named_in_a_removal_or_move_must_be_that_quiz(kind):
    """Gemini repeats the quiz's name in `name` (3 of 4 live removals, December 21, 2026)."""
    extra = {"before": "quiz:11"} if kind == "move_quiz" else {}
    action = parse({"kind": kind, "target": "quiz:12", "name": "Second quiz", **extra}).actions[0]
    assert action.name is None and action.affected[0] == {"id": "12", "name": "Second quiz"}
    with pytest.raises(content_agent.ReviewError, match="doesn't match"):
        parse({"kind": kind, "target": "quiz:12", "name": "First quiz", **extra})


def test_a_hidden_activity_named_in_the_plan_must_be_that_activity():
    snapshot = {**authoring_snapshot(), "activities": [{"id": "70", "name": "Forum 1", "module": "forum", "section": "8902", "visible": True}]}
    assert parse({"kind": "hide", "target": "activity:70", "name": "Forum 1"}, snapshot).actions[0].name is None
    with pytest.raises(content_agent.ReviewError, match="doesn't match"):
        parse({"kind": "hide", "target": "activity:70", "name": "Forum 2"}, snapshot)
    assert parse({"kind": "show", "target": "section:8902", "name": "Elsewhere"}).actions[0].name is None


def test_an_activity_is_worth_what_the_professor_says():
    """"10 points" was refused and asked for again, a second paid request (live, December 25, 2026)."""
    dates = {f"{name}[{part}]": [str(n)] for name in ("allowsubmissionsfromdate", "duedate")
             for part, n in (("day", 12), ("month", 1), ("year", 2097), ("hour", 23), ("minute", 59))}
    for kind, name in [("assignment", "grade[modgrade_point]"), ("forum", "grade_forum[modgrade_point]")]:
        action = {"kind": kind, "name": "Famous bridges", "section": "Week 1", "description": "Share your video.",
                  "closes": "2097-01-12T23:59:00"}
        for points in ([6, 4], [100], [30, 20], [12, 8], [5]):
            made = content_agent.Action.model_validate(
                {**action, "criteria": [{"criterion": f"Part {n}", "points": n} for n in points]})
            assert content_lesson.resource_fields({"controls": dates}, made, "<p>x</p>")[name] == str(sum(points))
        for points in ([60, 30], [60, 50], [3, 4]):  # a mistake in the addition
            with pytest.raises(ValueError, match="add up"):
                content_agent.Action.model_validate({**action, "criteria": [{"criterion": "x", "points": n} for n in points]})


def test_homework_graded_by_completion_needs_only_one_criterion():
    """"100 points for a complete answer" was refused twice and ended in "try again" (live, December 21, 2026)."""
    action = {"kind": "assignment", "name": "Essay", "section": "Week 1", "description": "Write one page.",
              "opens": "2097-01-10T00:00:00", "closes": "2097-01-12T23:59:00"}
    one = content_agent.Action.model_validate({**action, "criteria": [{"criterion": "Complete answer", "points": 100}]})
    assert [item.points for item in one.criteria] == [100]
    for criteria in ([], [{"criterion": "Complete answer", "points": 90}]):
        with pytest.raises(ValueError):
            content_agent.Action.model_validate({**action, "criteria": criteria})
