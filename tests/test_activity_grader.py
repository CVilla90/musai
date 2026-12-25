"""The activity-grader's first slice: setup plus read-only inventory shaping."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from musai.db import engine
from musai.grading import activity_grader as G
from musai.grading import activity_submission as S
from musai.grading import activity_submission_writer as SW
from musai.grading import activity_writer as W
from musai import jobs
from musai.models import Activity, Course, Professor
from musai.web.app import app
from musai.web.routes_grader import _queue_csrf


def test_a_bare_cmid_and_the_right_assignment_url_are_accepted():
    assert G.parse_assignment_ref("1070979", expected_host="virtual3") == 1070979
    assert G.parse_assignment_ref(
        "https://virtual3.uach.mx/mod/assign/view.php?id=1070979&action=grading",
        expected_host="virtual3",
    ) == 1070979


@pytest.mark.parametrize("bad", [
    "https://aulas1.uach.mx/mod/assign/view.php?id=1070979",
    "https://virtual3.uach.mx/mod/quiz/view.php?id=1070979",
    "https://virtual3.uach.mx/mod/assign/view.php?id=banana",
    "not a link",
])
def test_a_lookalike_assignment_reference_is_refused(bad):
    with pytest.raises(ValueError):
        G.parse_assignment_ref(bad, expected_host="virtual3")


def test_submission_states_are_language_tolerant_and_unknown_stays_unknown():
    assert G.normalize_status("submissionstatussubmitted", "Enviado para calificar") == "submitted"
    assert G.normalize_status("submissionstatus", "Sin entrega") == "missing"
    assert G.normalize_status("submissionstatus", "No submission") == "missing"
    assert G.normalize_status("submissionstatusreopened", "Reopened") == "other"


def test_rows_are_keyed_by_quickgrade_user_id_not_table_position():
    rows = G.shape_rows([{
        "moodle_user_id": "32579", "full_name": "Student One",
        "email": "a12345@uach.mx", "status_class": "submissionstatussubmitted",
        "status_text": "Enviado para calificar", "submitted_at": "Thursday",
        "file_names": ["page 12.jpeg"], "current_grade": "",
        "current_comment": "", "has_comment_field": True,
    }])
    assert rows[0]["moodle_user_id"] == "32579"
    assert rows[0]["status"] == "submitted"
    assert rows[0]["file_extensions"] == [".jpeg"]


def test_duplicate_quickgrade_identity_is_refused():
    row = {"moodle_user_id": "7", "status_text": "Sin entrega",
           "status_class": "submissionstatus", "has_comment_field": True}
    with pytest.raises(G.InventoryRefused, match="more than once"):
        G.shape_rows([row, row])


def test_title_identity_tolerates_moodle_punctuation_but_not_other_words():
    assert G._title_identity("📘 Workbook Activity — Parcial 1") == \
        G._title_identity("📘 Workbook Activity: Parcial 1")
    assert G._title_identity("Workbook Activity: Parcial 2") != \
        G._title_identity("Workbook Activity: Parcial 1")


def test_title_match_accepts_only_the_bounded_partial_one_display_suffix():
    assert G._titles_match(
        "📗 Workbook Practice #1 — Parcial 1", "📗 Workbook Practice #1")
    assert not G._titles_match(
        "📗 Workbook Practice #1 — Parcial 2", "📗 Workbook Practice #1")
    assert not G._titles_match(
        "📗 Workbook Practice #2 — Parcial 1", "📗 Workbook Practice #1")


def _inventory(*rows):
    return {
        "ok": True, "course_id": 1, "activity_id": 63, "moodle_cmid": 1070979,
        "activity_name": "Workbook", "deadline": "Sunday, 13 de September de 2026, 23:55",
        "participants": len(rows), "rows": list(rows),
    }


def _row(uid, status="missing", grade="", files=None):
    return {
        "moodle_user_id": str(uid), "full_name": f"Student {uid}",
        "email": f"a{uid}@uach.mx", "status": status, "submitted_at": "",
        "file_names": files or [], "current_grade": grade, "current_comment": "",
    }


def test_the_zero_plan_targets_only_ungraded_no_submission_rows():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    plan = W.build_zero_plan(_inventory(
        _row(1), _row(2, grade="8"), _row(3, status="submitted", files=["work.jpeg"])),
        timezone="America/Chihuahua",
        now=datetime(2026, 9, 1, 12, 0, tzinfo=ZoneInfo("America/Chihuahua")),
    )
    assert [row["moodle_user_id"] for row in plan["targets"]] == ["1"]
    assert plan["already_graded_missing_count"] == 1
    assert plan["submitted_count"] == 1
    assert plan["before_deadline"] is True
    assert plan["deadline_iso"].startswith("2026-09-13T23:55")


def test_any_submission_or_grade_change_changes_the_approved_fingerprint():
    before = W.build_zero_plan(_inventory(_row(1), _row(2)),
                               timezone="America/Chihuahua")
    after_submission = W.build_zero_plan(
        _inventory(_row(1), _row(2, status="submitted", files=["new.jpeg"])),
        timezone="America/Chihuahua")
    after_grade = W.build_zero_plan(_inventory(_row(1), _row(2, grade="0")),
                                    timezone="America/Chihuahua")
    assert len({before["roster_fingerprint"], after_submission["roster_fingerprint"],
                after_grade["roster_fingerprint"]}) == 3


_OLD_LAYOUT = """
  <table id="submissions"><thead><tr>
    <th class="header c0">Select</th><th class="header c1">User picture</th><th class="header c2 fullname">Name</th>
    <th class="header c3 email">Email address</th><th class="header c4 status">Status</th><th class="header c5 grade">Grade</th>
    <th class="header c6">Edit</th><th class="header c7">Last modified (submission)</th></tr></thead>
  <tbody><tr class="user7">
    <td class="cell c0"><input name="selectedusers" value="7"></td><td class="cell c1"><img alt=""></td>
    <td class="cell c2 fullname">Test Student One</td><td class="cell c3 email">a100000001@uach.mx</td>
    <td class="cell c4 status"><div class="submissionstatussubmitted">Submitted for grading</div></td>
    <td class="cell c5 grade"><input name="quickgrade_7" value=""></td><td class="cell c6"></td>
    <td class="cell c7"><time datetime="2026-12-01T10:00:00">1 Dec</time></td>
    <td><textarea name="quickgrade_comments_7"></textarea></td></tr></tbody></table>"""

#: Live virtual3, December 20, 2026: no picture column, the name in "username", the time with no class.
_NEW_LAYOUT = """
  <table id="submissions"><thead><tr>
    <th class="header c0">Seleccionar</th><th class="header c1 username">Nombre / Apellido(s)</th>
    <th class="header c2 email">Dirección Email</th><th class="header c3 status">Estatus</th>
    <th class="header c4 grade">Calificación</th><th class="header c5">Última modificación (entrega)</th>
    <th class="header c6">Envíos de archivo</th><th class="header c7">Comentarios al envío</th></tr></thead>
  <tbody><tr class="user8">
    <td class="cell c0"><input name="selectedusers" value="8"></td><td class="cell c1 username">Test Student Two</td>
    <td class="cell c2 email">a100000002@uach.mx</td>
    <td class="cell c3 status"><div class="submissionstatus">Sin entrega</div></td>
    <td class="cell c4 grade"><input name="quickgrade_8" value=""></td>
    <td class="cell c5"><time datetime="2026-12-02T11:00:00">2 dic</time></td><td class="cell c6"></td>
    <td class="cell c7">A comment the student wrote</td>
    <td><textarea name="quickgrade_comments_8"></textarea></td></tr></tbody></table>"""


@pytest.mark.parametrize("html, expected", [
    (_OLD_LAYOUT, ("7", "Test Student One", "a100000001@uach.mx", "submitted", "2026-12-01T10:00:00")),
    (_NEW_LAYOUT, ("8", "Test Student Two", "a100000002@uach.mx", "missing", "2026-12-02T11:00:00")),
])
def test_grading_rows_find_their_columns_by_name_in_both_moodle_layouts(html, expected):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)
        row, = G.shape_rows(page.evaluate(G._GRADING_ROWS_JS))
        browser.close()
    assert (row["moodle_user_id"], row["full_name"], row["email"], row["status"], row["submitted_at"]) == expected


def test_the_form_helper_fills_only_grade_inputs_and_never_feedback():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
          <form>
            <input name="quickgrade_1" value="">
            <textarea name="quickgrade_comments_1">Keep this feedback</textarea>
            <input name="quickgrade_2" value="">
            <textarea name="quickgrade_comments_2">Keep this too</textarea>
            <input type="submit" name="savequickgrades" value="Guardar">
          </form>
        """)
        _form, save = W.prepare_zero_form(page, ["1", "2"])
        assert page.locator('[name="quickgrade_1"]').input_value() == "0"
        assert page.locator('[name="quickgrade_2"]').input_value() == "0"
        assert page.locator('[name="quickgrade_comments_1"]').input_value() == \
            "Keep this feedback"
        assert page.locator('[name="quickgrade_comments_2"]').input_value() == "Keep this too"
        assert save.count() == 1
        browser.close()


NEW_FOOTER = """<div data-region="quick-grading-save">
  <input type="hidden" name="sendstudentnotifications" value="0" disabled>
  <input type="checkbox" name="sendstudentnotifications" checked>
  <button type="submit" class="btn btn-primary">Guardar</button></div>"""


@pytest.mark.parametrize("footer", [
    NEW_FOOTER,
    """<select name="sendstudentnotifications"><option value="1" selected>Yes</option><option value="0">No</option>
       </select><input type="submit" name="savequickgrades" value="Guardar">""",
    '<input type="submit" name="savequickgrades" value="Guardar">'], ids=["sticky footer", "yes/no list", "no control"])
def test_every_quick_grade_save_tells_moodle_not_to_notify_students(footer):
    """Found live on December 21, 2026: Moodle ticks "Notify student" by default, so a save would have emailed
    them, and its newer Save button has no name, so the save was refused."""
    from urllib.parse import parse_qs

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page, sent = browser.new_page(), []

        def answer(route):
            if route.request.method == "POST":
                sent.append(parse_qs(route.request.post_data, keep_blank_values=True))
            route.fulfill(content_type="text/html", body=f"""<button type="submit">Other</button>
              <form method="post" action="/save"><input name="quickgrade_1" value="">{footer}</form>""")

        page.route("**/*", answer)
        page.goto("https://moodle.test/grading")
        _form, save = W.prepare_zero_form(page, ["1"])
        assert W.save_once(page, save) is False
        assert len(sent) == 1 and sent[0]["sendstudentnotifications"] == ["0"] and sent[0]["quickgrade_1"] == ["0"]
        browser.close()


def test_a_save_that_cannot_be_silenced_never_happens():
    class Save:
        clicked = False

        def evaluate(self, _js):
            return False

        def click(self):
            self.clicked = True

    save = Save()
    with pytest.raises(G.InventoryRefused, match="notifications"):
        W.save_once(None, save)
    assert not save.clicked


def test_only_the_shared_step_ever_clicks_a_quick_grade_save():
    from pathlib import Path

    for path in Path("musai/grading").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        if path.name != "activity_writer.py":
            assert "savequickgrades" not in source and "quick-grading-save" not in source, path.name
        assert source.count("SAVE_CONTROL)") == 0 or "save_once(" in source, path.name


def test_the_form_helper_refuses_to_overwrite_an_existing_grade():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
          <form><input name="quickgrade_1" value="7">
          <input type="submit" name="savequickgrades"></form>
        """)
        with pytest.raises(G.InventoryRefused, match="changed"):
            W.prepare_zero_form(page, ["1"])
        browser.close()


def _download(**overrides):
    base = {
        "ok": True, "course_id": 1, "activity_id": 63, "moodle_cmid": 1070979,
        "activity_name": "Workbook", "moodle_user_id": "33110",
        "full_name": "Student One", "email": "a1@uach.mx", "submitted_at": "Thursday",
        "current_grade": "", "current_comment": "", "file_names": ["page.jpeg"],
        "artifacts": [{"sha256": "a" * 64, "bytes": 1234,
                       "content_type": "image/jpeg", "original_name": "page.jpeg"}],
    }
    return {**base, **overrides}


def test_downloaded_filename_text_uses_the_same_whitespace_shape_as_inventory():
    assert S._normalize_filename_text("  page\n  10.pdf  ") == "page 10.pdf"


def test_the_single_submission_plan_is_bound_to_artifact_grade_and_feedback():
    plan = SW.build_submission_plan(
        _download(), maximum_points=100, grade=0,
        feedback="This is a notebook page, not the required book page.",
        criteria=[{"key": "physical_book", "satisfied": False}],
    )
    changed = SW.build_submission_plan(
        _download(artifacts=[{"sha256": "b" * 64, "bytes": 1234,
                              "content_type": "image/jpeg",
                              "original_name": "page.jpeg"}]),
        maximum_points=100, grade=0,
        feedback="This is a notebook page, not the required book page.",
        criteria=[],
    )
    assert plan["mode"] == "submission_dryrun"
    assert plan["proposed_grade"] == "0"
    assert plan["artifact_fingerprint"] != changed["artifact_fingerprint"]


def test_submitted_work_requires_feedback_and_never_overwrites_a_grade():
    with pytest.raises(G.InventoryRefused, match="feedback"):
        SW.build_submission_plan(
            _download(), maximum_points=100, grade=75, feedback="", criteria=[])
    with pytest.raises(G.InventoryRefused, match="already has a grade"):
        SW.build_submission_plan(
            _download(current_grade="10"), maximum_points=100, grade=75,
            feedback="Reason", criteria=[])


def test_an_explicit_regrade_is_bound_to_the_exact_existing_zero_and_comment():
    plan = SW.build_submission_plan(
        _download(current_grade="0.00", current_comment="Earlier no-submission zero"),
        maximum_points=100, grade=87.5, feedback="87.5/100: 3/4 lectura.",
        criteria=[], allow_existing=True,
    )
    assert plan["expected_current_grade"] == "0.00"
    assert plan["expected_current_comment"] == "Earlier no-submission zero"


def test_the_submission_form_fills_only_the_approved_grade_and_comment():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
          <form id="quick">
            <input name="quickgrade_1" value="0">
            <textarea name="quickgrade_comments_1"></textarea>
            <input name="quickgrade_2" value="">
            <textarea name="quickgrade_comments_2"></textarea>
            <input type="submit" name="savequickgrades" value="Save">
          </form>
        """)
        save = SW.prepare_submission_form(
            page, moodle_user_id="2", grade="75", feedback="Specific reason")
        assert save.count() == 1
        assert page.locator('[name="quickgrade_1"]').input_value() == "0"
        assert page.locator('[name="quickgrade_comments_1"]').input_value() == ""
        assert page.locator('[name="quickgrade_2"]').input_value() == "75"
        assert page.locator('[name="quickgrade_comments_2"]').input_value() == \
            "Specific reason"
        browser.close()


def test_the_submission_form_can_replace_only_the_expected_existing_values():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
          <form>
            <input name="quickgrade_1" value="0.00">
            <textarea name="quickgrade_comments_1">Old zero</textarea>
            <input type="submit" name="savequickgrades" value="Save">
          </form>
        """)
        SW.prepare_submission_form(
            page, moodle_user_id="1", grade="75", feedback="Three errors.",
            expected_current_grade="0.00", expected_current_comment="Old zero",
        )
        assert page.locator('[name="quickgrade_1"]').input_value() == "75"
        assert page.locator('[name="quickgrade_comments_1"]').input_value() == "Three errors."
        browser.close()


def test_pdf_is_an_allowed_vision_artifact_type():
    assert S.SUPPORTED_ARTIFACT_TYPES["application/pdf"] == ".pdf"


def test_heic_and_heif_are_allowed_without_lossy_conversion():
    assert S.SUPPORTED_ARTIFACT_TYPES["image/heic"] == ".heic"
    assert S.SUPPORTED_ARTIFACT_TYPES["image/heif"] == ".heif"


def test_mp4_is_allowed_for_local_frame_sampling():
    assert S.SUPPORTED_ARTIFACT_TYPES["video/mp4"] == ".mp4"


def test_generic_binary_is_heic_only_when_its_ftyp_brand_says_so():
    heic = (24).to_bytes(4, "big") + b"ftyp" + b"heic" + b"\x00\x00\x00\x00" + b"mif1heic"
    heif = (20).to_bytes(4, "big") + b"ftyp" + b"mif1" + b"\x00\x00\x00\x00" + b"mif1"
    assert S._sniff_iso_image_type(heic) == "image/heic"
    assert S._sniff_iso_image_type(heif) == "image/heif"
    assert S._sniff_iso_image_type(b"not really a heic file") == ""


def test_an_implicit_submission_choice_refuses_multiple_students():
    inventory = _inventory(
        _row(1, status="submitted", files=["one.jpeg"]),
        _row(2, status="submitted", files=["two.jpeg"]),
    )
    with pytest.raises(G.InventoryRefused, match="exactly one"):
        S.choose_single_ungraded_submission(inventory)


def test_submission_download_urls_cannot_leave_the_authenticated_moodle_host():
    with pytest.raises(G.InventoryRefused, match="outside"):
        S._safe_artifact_url(
            "https://evil.example/pluginfile.php/1/assignsubmission_file/submission_files/2/x.jpg",
            host="virtual3.uach.mx",
        )


def _activity(course_id: int, name: str = "📘 Workbook Activity: Test") -> int:
    with Session(engine) as sess:
        row = Activity(course_id=course_id, name=name, moodle_item_name=name,
                       moodle_modname="assign", category="general")
        sess.add(row)
        sess.commit()
        sess.refresh(row)
        return row.id


def test_setup_saves_the_link_and_optional_guide_in_musai_only(sign_in, my_course):
    professor_id, course_id = my_course
    activity_id = _activity(course_id)
    client = sign_in(TestClient(app))
    with Session(engine) as sess:
        csrf = _queue_csrf(sess.get(Professor, professor_id), sess.get(Course, course_id))
    response = client.post(
        f"/courses/{course_id}/activities/{activity_id}/grader/setup",
        data={
            "moodle_ref": "https://virtual3.uach.mx/mod/assign/view.php?id=1070979",
            "guide": "Flag a missing handwritten date for me.",
            "csrf": csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with Session(engine) as sess:
        row = sess.get(Activity, activity_id)
        assert row.moodle_cmid == 1070979 and row.moodle_modname == "assign"
        assert row.ai_gradable is True
        assert row.rubric == "Flag a missing handwritten date for me."


def test_the_activity_list_and_detail_render_after_the_database_session_closes(sign_in,
                                                                                my_course):
    _professor_id, course_id = my_course
    activity_id = _activity(course_id, "📘 Workbook Activity: Render")
    client = sign_in(TestClient(app))
    listing = client.get(f"/courses/{course_id}/grader")
    detail = client.get(f"/courses/{course_id}/activities/{activity_id}/grader")
    assert listing.status_code == 200 and "Workbook Activity: Render" in listing.text
    assert detail.status_code == 200 and "Graded out of 100" in detail.text


def test_removing_the_override_keeps_the_assignment_binding(sign_in, my_course):
    _professor_id, course_id = my_course
    activity_id = _activity(course_id, "📘 Workbook Activity: Remove guide")
    with Session(engine) as sess:
        row = sess.get(Activity, activity_id)
        row.moodle_cmid, row.rubric, row.ai_gradable = 77, "temporary", True
        sess.add(row)
        sess.commit()
    client = sign_in(TestClient(app))
    response = client.post(
        f"/courses/{course_id}/activities/{activity_id}/grader/guide/remove",
        follow_redirects=False,
    )
    assert response.status_code == 303
    with Session(engine) as sess:
        row = sess.get(Activity, activity_id)
        assert row.rubric is None
        assert row.moodle_cmid == 77 and row.ai_gradable is True


def test_refresh_refuses_before_a_browser_when_no_assignment_is_bound(sign_in, my_course,
                                                                       monkeypatch):
    _professor_id, course_id = my_course
    activity_id = _activity(course_id, "📘 Workbook Activity: No link")
    monkeypatch.setattr("musai.web.routes_grader.jobs.start",
                        lambda *a, **k: pytest.fail("a job started before setup"))
    client = sign_in(TestClient(app))
    response = client.post(
        f"/courses/{course_id}/activities/{activity_id}/grader/refresh")
    assert response.status_code == 409


def test_live_zero_save_needs_both_batch_and_early_deadline_confirmation(sign_in, my_course,
                                                                         monkeypatch):
    _professor_id, course_id = my_course
    activity_id = _activity(course_id, "📘 Workbook Activity: Confirm zeroes")
    with Session(engine) as sess:
        row = sess.get(Activity, activity_id)
        row.moodle_cmid, row.ai_gradable = 1070979, True
        sess.add(row)
        sess.commit()
    plan_id = jobs.create(jobs.ACTIVITY_ZERO_DRYRUN, owner="professor@uach.mx", params={
        "target": f"{course_id}:{activity_id}", "course_id": course_id,
        "activity_id": activity_id,
    })
    jobs.update(plan_id, status="done", result={
        "ok": True, "mode": "zero_dryrun", "outcome": "planned",
        "course_id": course_id, "activity_id": activity_id, "moodle_cmid": 1070979,
        "target_count": 2, "before_deadline": True, "roster_fingerprint": "abc",
    })
    monkeypatch.setattr("musai.web.routes_grader.jobs.start",
                        lambda *a, **k: pytest.fail("a live job started without confirmation"))
    client = sign_in(TestClient(app))
    url = f"/courses/{course_id}/activities/{activity_id}/grader/zeros/apply"
    assert client.post(url, data={"plan_job_id": str(plan_id)}).status_code == 409
    assert client.post(url, data={"plan_job_id": str(plan_id),
                                  "confirm": "save"}).status_code == 409


def test_the_read_adapter_contains_no_grade_or_comment_writer():
    source = Path(G.__file__).read_text(encoding="utf-8")
    for forbidden in ("savequickgrades", ".fill(", "generate_content", "from_bytes"):
        assert forbidden not in source


#: Live virtual3, December 21, 2026: the name is in the breadcrumb, the dates in their own box, and homework made
#: in the chat describes itself in its own words.
_ASSIGN_PAGE = """<ol class="breadcrumb"><li>Course</li><li>My essay</li></ol>
  <div data-region="activity-dates"><div><strong>Abrió:</strong> lunes, 21 de diciembre de 2026, 00:00</div>
    <div><strong>Cierre:</strong> lunes, 21 de diciembre de 2026, 19:15</div></div>
  <div id="intro">Write one page about your week.</div>
  <table><tr><th>Participantes</th><td>16</td></tr></table>"""


def test_homework_is_identified_by_its_own_title_and_its_due_date_is_read():
    from types import SimpleNamespace

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=_ASSIGN_PAGE))
        meta = G.read_meta_on_page(page, host="moodle.test", activity=SimpleNamespace(moodle_cmid=7, name="My essay"))
        assert meta["deadline"] == "lunes, 21 de diciembre de 2026, 19:15" and meta["participants"] == 16
        with pytest.raises(G.InventoryRefused, match="calls itself"):
            G.read_meta_on_page(page, host="moodle.test", activity=SimpleNamespace(moodle_cmid=7, name="Another essay"))
        with pytest.raises(G.InventoryRefused, match="calls itself"):  # a reviewed description is still checked
            G.read_meta_on_page(page, host="moodle.test", activity=SimpleNamespace(moodle_cmid=7, name="My essay"),
                                expected_description_title="My essay")
        browser.close()


@pytest.mark.parametrize(("text", "hour"), [
    ("Monday, 21 December 2026, 7:15 PM", 19), ("Monday, 21 December 2026, 12:05 AM", 0),
    ("lunes, 21 de diciembre de 2026, 7:15 p. m.", 19), ("lunes, 21 de diciembre de 2026, 07:15", 7)])
def test_a_deadline_on_a_twelve_hour_clock_is_not_read_twelve_hours_early(text, hour):
    assert W.parse_deadline(text, timezone="America/Mexico_City").hour == hour


def test_a_deadline_that_cannot_be_read_still_asks_before_zeroes():
    inventory = _inventory(_row(1))
    assert W.build_zero_plan({**inventory, "deadline": "soon"}, timezone="America/Chihuahua")["before_deadline"] is True
    assert W.build_zero_plan({**inventory, "deadline": ""}, timezone="America/Chihuahua")["before_deadline"] is False


class _GradingPage:
    """A newer Moodle's grading page: what it shows follows two display preferences set from its address."""

    def __init__(self, browser, students, *, quick, size, toggle=True):
        self.students, self.quick, self.size, self.toggle, self.asked = students, quick, size, toggle, []
        self.page = browser.new_page()
        self.page.route("**/*", self.serve)

    def serve(self, route):
        from urllib.parse import parse_qs, urlparse

        asked = {key: value[0] for key, value in parse_qs(urlparse(route.request.url).query).items()}
        self.asked.append(route.request.url)
        self.quick = asked.get("quickgrading", self.quick)
        self.size = asked.get("perpage", self.size)
        shown = self.students if self.size == "-1" else self.students[:int(self.size)]
        rows = "".join(f'<tr><td class="cell c1">{name}</td><td class="cell c2">{name}@uach.mx</td><td>' + (
            f'<input name="quickgrade_{n}"><textarea name="quickgrade_comments_{n}"></textarea>' if self.quick == "1" else "-")
            + "</td></tr>" for n, name in enumerate(shown, 1))
        sizes = "".join(f'<option value="{n}" {"selected" if n == self.size else ""}>{n}</option>' for n in ("10", "20", "-1"))
        checkbox = f'<input type="checkbox" id="quickgrading-6b2" {"checked" if self.quick == "1" else ""}>' if self.toggle else ""
        route.fulfill(content_type="text/html", body=f'{checkbox}<form><table><thead><tr><th class="header c1 fullname">Name</th>'
                      f'<th class="header c2 email">Email</th></tr></thead>{rows}</table></form><select name="perpage">{sizes}</select>')


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.mark.parametrize("students, counted, quick, size, visits", [
    (5, 5, "1", "10", 1), (5, 5, "0", "10", 2), (39, 39, "1", "10", 2), (39, 39, "0", "10", 3), (39, 39, "1", "-1", 1),
    (11, 10, "1", "10", 2),  # ten students and the professor's own test: a full page hides one
    (6, 5, "1", "10", 1)])
def test_every_student_is_read_whatever_the_professor_last_chose_to_see(browser, students, counted, quick, size, visits):
    moodle = _GradingPage(browser, [f"a{100000 + n}" for n in range(students)], quick=quick, size=size)
    activity = SimpleNamespace(moodle_cmid=55, name="Homework")
    rows = G.read_rows_on_page(moodle.page, host="virtual3.uach.mx", activity=activity, participants=counted)
    assert len(rows) == students and len(moodle.asked) == visits
    assert all("virtual3.uach.mx/mod/assign/view.php?id=55&action=grading" in url for url in moodle.asked)
    moodle.page.close()


@pytest.mark.parametrize("students, counted, toggle, reason", [(3, 5, True, "5 participants"), (3, 3, False, "no Moodle quick")])
def test_a_table_that_misses_students_or_has_no_switch_is_still_refused(browser, students, counted, toggle, reason):
    moodle = _GradingPage(browser, [f"a{n}" for n in range(students)], quick="1" if toggle else "0", size="10", toggle=toggle)
    with pytest.raises(G.InventoryRefused, match=reason):
        G.read_rows_on_page(moodle.page, host="virtual3.uach.mx",
                                          activity=SimpleNamespace(moodle_cmid=55, name="Homework"), participants=counted)
    moodle.page.close()
