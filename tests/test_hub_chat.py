"""The course home page through the Course Assistant chat (the owner's pilot core, December 21, 2026).

"Change the WhatsApp group link to …", "cambia mi foto de la portada": Gemini sees the home page's fields and
their current values, never students. The card shows each field before and after; Approve saves the fields as
the Home page saves them and publishes the page through the Home page's own job (never over a section written
outside MUS+AI).
"""
import json

import pytest
from sqlmodel import Session, select

from musai.ai import gemini
from musai.assistant import course_hub, course_reader
from musai.coursebuild import hub, hub_store
from musai.db import engine
from musai.models import AuditLog, Course
from musai.web.app import app  # noqa: F401  (registers the routes first)
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_questions import REAL_ROUTE
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)

OWNER = "professor@uach.mx"
GROUP = "https://chat.whatsapp.com/SyntheticInvite123"


@pytest.fixture
def hub_chat(weighted_course, monkeypatch):  # noqa: F811
    client, course_id, _period, _activities, _token = weighted_course
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        course.moodle_server = "virtual3"
        sess.add(course)
        sess.commit()
        hub_store.save_profile(sess, {"professor_name": "Synthetic Professor", "whatsapp_phone": "+52 614 000 0000"},
                               hub_store.profile_owner_for(course))
        hub_store.save_course(sess, course_id, {"course_tagline": "Old tagline"})
    answers, published = {}, []

    def generate(**kwargs):
        name = kwargs["profile"].name
        if name == "course_router":
            return gemini.AiResult(ok=True, text='{"kind": "home"}', calls=1)
        assert name == "hub_chat"
        answers["sent"] = json.loads(kwargs["contents"])
        answers["schema"] = kwargs["response_schema"]
        return gemini.AiResult(ok=True, text=json.dumps(answers["next"]), calls=1)

    def start_publish(course_id, html, section, dry_run, target="label", overwrite_foreign=False, owner=""):
        published.append({"course": course_id, "html": html, "section": section, "dry_run": dry_run,
                          "target": target, "overwrite": overwrite_foreign, "owner": owner})
        return 4242

    from musai.coursebuild import jobs as publish_jobs
    monkeypatch.setattr(course_reader, "route", REAL_ROUTE)
    monkeypatch.setattr(gemini, "generate", generate)
    monkeypatch.setattr(publish_jobs, "start_publish", start_publish)
    monkeypatch.setattr(publish_jobs, "get_job", lambda job_id: {"status": "running", "result": None})
    return client, course_id, answers, published


def _csrf(course_id):
    with Session(engine) as sess:
        return routes_content._csrf(sess.get(Course, course_id).professor_id, course_id)


def _ask(client, course_id, answers, answer, prompt="Change the WhatsApp group link"):
    answers["next"] = answer
    sent = client.post(f"/courses/{course_id}/content-assistant/propose", data={"csrf": _csrf(course_id), "prompt": prompt})
    assert sent.status_code == 200, (sent.status_code, sent.text[:300])
    return wait(OWNER)


def _approve(client, course_id, job_id):
    return client.post(f"/courses/{course_id}/content-assistant/{job_id}/home/apply", data={"csrf": _csrf(course_id)},
                       headers={"HX-Request": "true"})


def _set(*changes):
    return {"intent": "set", "changes": [{"field": key, "value": value} for key, value in changes]}


@pytest.mark.parametrize("prompt", ["Change the WhatsApp group link to https://chat.whatsapp.com/x",
                                    "cambia mi foto de la portada", "Update the home page description",
                                    "pon el grupo de whatsapp nuevo en la página de inicio"])
def test_home_page_requests_reach_the_router(prompt):
    assert course_reader.needs_router(prompt)


def test_a_home_page_change_is_proposed_then_saved_and_published_on_approve(hub_chat):
    client, course_id, answers, published = hub_chat
    job = _ask(client, course_id, answers, _set(("whatsapp_group_url", GROUP), ("theme", "green")))
    result = job["result"]
    assert result["route"] == "home"
    sent = {field["key"]: field for field in answers["sent"]["fields"]}
    assert sent["course_tagline"]["value"] == "Old tagline" and sent["theme"]["allowed"][0] == "teal-blue"
    assert answers["schema"]["properties"]["changes"]["items"]["properties"]["field"]["enum"] == list(hub.BY_KEY)
    text = result["answer"]["text"]
    assert "**Course home page** · proposed changes." in text
    assert f"→ **{GROUP}**" in text and "- WhatsApp group link: " in text
    assert "→ **Green**" in text and "part of your profile" not in text
    assert "data-home-apply" in client.get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert not published  # nothing is saved or published before Approve
    with Session(engine) as sess:
        assert "whatsapp_group_url" not in hub_store.load_course(sess, course_id) or not hub_store.load_course(
            sess, course_id).get("whatsapp_group_url")

    done = _approve(client, course_id, job["id"])
    assert done.status_code == 200 and "data-home-saved" in done.text, done.text[:400]
    with Session(engine) as sess:
        own = hub_store.load_course(sess, course_id)
        audit = sess.exec(select(AuditLog).where(AuditLog.action == "course_hub_saved")).all()[-1]
    assert own["whatsapp_group_url"] == GROUP and own["theme"] == "green" and own["course_tagline"] == "Old tagline"
    assert audit.dry_run is False and json.loads(audit.detail_json)["via"] == "course_assistant"
    [publish] = published
    assert (publish["section"], publish["target"], publish["overwrite"], publish["dry_run"]) == (0, "section_summary", False, False)
    assert GROUP in publish["html"]
    again = _approve(client, course_id, job["id"])
    assert "data-home-refused" in again.text and len(published) == 1  # one approval, one publish


def test_a_profile_field_says_it_reaches_every_course_and_saves_in_the_profile(hub_chat):
    client, course_id, answers, published = hub_chat
    job = _ask(client, course_id, answers, _set(("professor_name", "Dr. Synthetic Professor")), prompt="Change my name on the home page")
    assert "part of your profile" in job["result"]["answer"]["text"]
    assert "data-home-saved" in _approve(client, course_id, job["id"]).text
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
        profile = hub_store.load_profile(sess, hub_store.profile_owner_for(course))
        own = hub_store.load_course(sess, course_id)
    assert profile["professor_name"] == "Dr. Synthetic Professor" and profile["whatsapp_phone"] == "+52 614 000 0000"
    assert "professor_name" not in own or not own.get("professor_name")


def test_a_home_page_saved_elsewhere_after_the_card_refuses_its_approve(hub_chat):
    client, course_id, answers, published = hub_chat
    job = _ask(client, course_id, answers, _set(("course_tagline", "New tagline")))
    with Session(engine) as sess:
        hub_store.save_course(sess, course_id, {"course_tagline": "Edited on the Home page"})
    refused = _approve(client, course_id, job["id"])
    assert "data-home-refused" in refused.text and "changed since this proposal" in refused.text and not published


@pytest.mark.parametrize(("answer", "says"), [
    ({"intent": "unclear", "message": "Which link?"}, "Which link?"),
    ({"intent": "set", "changes": [{"field": "theme", "value": "purple"}]}, "Choose Color from"),
    ({"intent": "set", "changes": [{"field": "whatsapp_group_url", "value": "http://chat.whatsapp.com/x"}]}, "https://"),
    ({"intent": "set", "changes": [{"field": "course_tagline", "value": "Old tagline"}]}, "already says that"),
    ({"intent": "set", "changes": [{"field": "nope", "value": "x"}]}, "Say which part"),
])
def test_a_request_that_cannot_become_a_card_gets_a_question(hub_chat, answer, says):
    client, course_id, answers, published = hub_chat
    result = _ask(client, course_id, answers, answer)["result"]
    assert says in result["answer"]["text"] and "home" not in {k for k, v in result.items() if v and k == "home"}


def test_an_unsafe_page_is_never_published(hub_chat, monkeypatch):
    client, course_id, answers, published = hub_chat
    job = _ask(client, course_id, answers, _set(("course_tagline", "New tagline")))
    monkeypatch.setattr("musai.coursebuild.render.lint", lambda html: ["a script tag"])
    refused = _approve(client, course_id, job["id"])
    assert "data-home-refused" in refused.text and "safe to publish" in refused.text and not published
    with Session(engine) as sess:
        assert hub_store.load_course(sess, course_id)["course_tagline"] == "Old tagline"  # nothing saved either


def test_a_change_that_breaks_the_page_carries_the_home_pages_warning(hub_chat):
    client, course_id, answers, published = hub_chat
    with Session(engine) as sess:
        hub_store.save_course(sess, course_id, {"course_tagline": "Old tagline", "whatsapp_group_url": GROUP})
    job = _ask(client, course_id, answers, _set(("whatsapp_group_url", "")), prompt="quita el grupo de whatsapp")
    assert "⚠ Add the WhatsApp group link for this course" in job["result"]["answer"]["text"]
    fine = _ask(client, course_id, answers, _set(("course_tagline", "New tagline")))
    assert "⚠" not in fine["result"]["answer"]["text"]  # the page's older warnings are not repeated


def test_a_mexican_number_without_its_country_code_still_links():
    """Gemini wrote "614 555 1234" live (December 21, 2026); wa.me/6145551234 reaches no one."""
    assert hub._wa_me("614 555 1234") == "https://wa.me/526145551234"
    assert hub._wa_me("+52 614 555 1234") == "https://wa.me/526145551234"
    assert hub._wa_me("+1 415 555 0100") == "https://wa.me/14155550100"


@pytest.mark.parametrize("testing", [True, False])
def test_a_capacitacion_course_gets_the_home_page_only_where_the_home_page_opens(hub_chat, monkeypatch, testing):
    """Found live (December 21, 2026): the chat offered a card for a Capacitación course whose Approve then
    answered 409. The Home page and its chat card now open where Dates does: the owner's testing courses."""
    from musai import moodle_spaces
    from musai.web import deps

    client, course_id, answers, published = hub_chat
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        course.moodle_env, course.moodle_server = "staging", "capacitacion"
        sess.add(course)
        sess.commit()
    for module in (deps, routes_content):  # the owner's own .env must not decide this
        monkeypatch.setattr(module, "capacitacion_access", lambda professor, sess=None: True)
    for module in (deps, moodle_spaces):
        monkeypatch.setattr(module, "capacitacion_testing", lambda professor, course: testing)
    job = _ask(client, course_id, answers, _set(("theme", "green")), prompt="Make the home page green")
    if not testing:
        assert "home" not in job["result"]
        assert course_hub.UNAVAILABLE in job["result"]["answer"]["text"] and not published
        return
    done = _approve(client, course_id, job["id"])
    assert done.status_code == 200 and "data-home-saved" in done.text, done.text[:300]
    assert len(published) == 1 and client.get(f"/courses/{course_id}/hub").status_code == 200


def test_an_inline_picture_never_goes_to_gemini(hub_chat):
    client, course_id, answers, _published = hub_chat
    picture = "data:image/png;base64," + "A" * 50000
    with Session(engine) as sess:
        owner = hub_store.profile_owner_for(sess.get(Course, course_id))
        photo = next(f.key for f in hub.FIELDS if f.scope == "profile" and "photo" in f.key)
        hub_store.save_profile(sess, {**hub_store.load_profile(sess, owner), photo: picture}, owner)
    job = _ask(client, course_id, answers, _set((photo, course_hub.INLINE), ("course_tagline", "New tagline")))
    assert "base64" not in json.dumps(answers["sent"])
    assert next(f["value"] for f in answers["sent"]["fields"] if f["key"] == photo) == course_hub.INLINE
    assert [row["key"] for row in job["result"]["home"]["changes"]] == ["course_tagline"]


def test_a_page_whose_publish_failed_can_be_published_again(hub_chat):
    from musai.coursebuild import jobs as publish_jobs
    from musai.models import JobRequest
    from musai.web.routes_hub import HUB_SECTION

    client, course_id, answers, published = hub_chat
    same = _set(("course_tagline", "Old tagline"))
    assert not _ask(client, course_id, answers, same)["result"].get("home")  # nothing to change, nothing failed
    with Session(engine) as sess:
        sess.add(JobRequest(kind=publish_jobs.KIND, status="failed", requested_by=OWNER, result_json="{}",
                            params_json=json.dumps({"course_id": course_id, "section": HUB_SECTION, "dry_run": False,
                                                    "target": publish_jobs.SECTION_SUMMARY})))
        sess.commit()
    job = _ask(client, course_id, answers, same)
    assert job["result"]["home"]["changes"] == []
    assert _approve(client, course_id, job["id"]).status_code == 200
    assert len(published) == 1 and "Old tagline" in published[0]["html"]
