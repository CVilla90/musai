import io
import subprocess
from datetime import date
from unittest.mock import MagicMock, Mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from musai.automation.messaging import MessagingRefused
from musai.messaging import inbox
from musai.models import Course, Enrollment, Professor, Semester, Student


@pytest.mark.parametrize(
    ("profile_id", "session_id", "accepted"),
    [(None, 42, True), ("42", 42, True), ("999", 42, False), ("42", None, False)],
)
def test_inbox_uses_authenticated_session_identity(monkeypatch, profile_id, session_id, accepted):
    origin = "https://virtual3.uach.mx"
    identity = Mock(username="inbox-owner")
    session = MagicMock()
    browser = session.__enter__.return_value
    context = browser.context.return_value
    page = context.new_page.return_value
    page.url = f"{origin}/user/index.php?id=101&perpage=200"
    page.evaluate.side_effect = [
        {"me": profile_id, "rows": [
            {"user_id": "42", "email": "a111111@uach.mx"},
            {"user_id": "123", "email": "a222222@uach.mx"},
        ]},
        {"userId": session_id, "wwwroot": origin, "sesskey": "fixture-key"},
    ]
    monkeypatch.setattr(inbox, "MessagingSession", Mock(return_value=session))
    monkeypatch.setattr(inbox.moodle_direct, "open_course", Mock(return_value=origin))
    monkeypatch.setattr(inbox.moodle_direct, "open_page", Mock())
    incoming = Mock(return_value=[])
    monkeypatch.setattr(inbox, "_incoming", incoming)

    roster_numbers = {"111111", "222222"}
    if accepted:
        assert inbox._read_moodle(identity, "virtual3.uach.mx", "101", roster_numbers) == (
            "42", {"123": "222222"}, [],
        )
        incoming.assert_called_once_with(page, origin, "42", "fixture-key")
    else:
        with pytest.raises(MessagingRefused, match="Could not load the Moodle inbox"):
            inbox._read_moodle(identity, "virtual3.uach.mx", "101", roster_numbers)
        incoming.assert_not_called()
    browser.release.assert_called_once_with(context)


def test_inbox_checks_ownership_filters_senders_and_orders_messages(session, monkeypatch):
    owner = Professor(email="inbox-owner@uach.mx", full_name="Inbox Owner")
    other = Professor(email="another-professor@uach.mx", full_name="Another Professor")
    term = Semester(name="Inbox fixture", starts_on=date(2026, 9, 1), ends_on=date(2026, 12, 31))
    student = Student(matricula="111111", full_name="Fixture Student")
    session.add_all([owner, other, term, student])
    session.flush()
    course, second, private = [
        Course(professor_id=professor.id, semester_id=term.id, subject=subject, level=1,
               group_code=group, moodle_course_id="101", moodle_server="virtual3")
        for professor, group, subject in [(owner, "G1", "English"), (owner, "G2", "Writing"),
                                          (other, "G3", "Private")]
    ]
    session.add_all([course, second, private])
    session.flush()
    session.add_all([Enrollment(course_id=row.id, student_id=student.id) for row in (course, second, private)])
    session.commit()
    monkeypatch.setattr(inbox, "engine", session.get_bind())
    monkeypatch.setattr(inbox, "resolve_for_professor", lambda professor: professor)

    def read(professor, host, moodle_id, names):
        assert professor.id == owner.id
        assert names == {"111111": "Fixture Student"}
        return "1", {"123": "111111"}, [
            {"id": 1, "useridfrom": 123, "useridto": 1, "timecreated": 100, "text": "Older"},
            {"id": 2, "useridfrom": 456, "useridto": 1, "timecreated": 200, "text": "Unenrolled"},
            {"id": 3, "useridfrom": 123, "useridto": 999, "timecreated": 300, "text": "Other inbox"},
            {"id": 4, "useridfrom": 123, "useridto": 1, "timecreated": 400, "text": "<p>Newer &amp; safe</p>"},
        ]

    monkeypatch.setattr(inbox, "_read_moodle", read)
    result = inbox.read_course_inbox(owner.id, course.id)
    assert [row["text"] for row in result["messages"]] == ["Newer & safe", "Older"]
    assert result["messages"][0]["groups"] == ["G1 · English", "G2 · Writing"]
    assert result["scanned"] == 4
    with pytest.raises(MessagingRefused):
        inbox.read_course_inbox(other.id, course.id)


def test_sega_check_uses_only_the_professors_saved_login(session, monkeypatch):
    from musai import professors
    from musai.automation import sega_exams
    from musai.security import vault
    from musai.web import routes_settings

    monkeypatch.setattr(routes_settings, "engine", session.get_bind())
    monkeypatch.setattr(vault, "decrypt", lambda token: f"decrypted:{token}")
    monkeypatch.setattr(routes_settings.jobs, "update", lambda *args, **kwargs: None)
    professor = Professor(email="sega-fixture@uach.mx", full_name="SEGA Fixture")
    session.add(professor)
    session.commit()
    assert not routes_settings._check_sega(1, professor.id, "en")["ok"]

    from musai.models import ProfessorCredential

    credential = ProfessorCredential(professor_id=professor.id, system=professors.SEGA,
                                     username="synthetic", secret_enc="fixture-token")
    session.add(credential)
    session.commit()
    calls = []
    monkeypatch.setattr(sega_exams, "check_sign_in", lambda *args: calls.append(args))
    assert routes_settings._check_sega(1, professor.id, "en") == {"ok": True}
    assert calls == [("synthetic", "decrypted:fixture-token")]
    session.refresh(credential)
    assert credential.last_ok_at is not None


def test_install_assets_work_signed_out():
    from musai.web.app import app

    client = TestClient(app, follow_redirects=False)
    response = client.get("/manifest.webmanifest")
    assert response.headers["content-type"] == "application/manifest+json"
    manifest = response.json()
    assert manifest["start_url"] == "/" and manifest["display"] == "standalone"
    for icon in manifest["icons"]:
        png = client.get(icon["src"])
        width, height = map(int, icon["sizes"].split("x"))
        assert png.headers["content-type"] == "image/png"
        assert (int.from_bytes(png.content[16:20], "big"), int.from_bytes(png.content[20:24], "big")) == (width, height)
    # The browser tab shows the same file Windows shows: small sizes drawn on their own, not shrunk.
    tab = client.get("/favicon.ico")
    assert tab.status_code == 200 and tab.headers["content-type"] == "image/x-icon"
    assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= Image.open(io.BytesIO(tab.content)).ico.sizes()


def test_no_program_file_is_missing_from_the_repository():
    """The installer is built from a clean copy: a file git ignores works here and is missing there."""
    from musai import paths

    if not (paths.PROGRAM / ".git").exists():
        pytest.skip("not a git copy")
    ignored = subprocess.run(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "musai", "installer"],
        cwd=paths.PROGRAM, capture_output=True, text=True, check=True).stdout.splitlines()
    assert [name for name in ignored if "__pycache__" not in name and not name.endswith(".md")] == []


def test_the_desktop_app_uses_the_logo():
    from musai import paths
    from musai.desktop import window

    assert Image.open(window.ICON).size == (64, 64)  # next to the clock
    opening, problem = window._page("Abriendo…", working=True), window._page("Algo falló")
    assert opening.count("<rect") == problem.count("<rect") == 10
    assert 'class="working"' in opening and 'class="working"' not in problem
    for recipe in ("installer/build.py", "installer/musai.spec"):
        assert "app-icon.ico" in (paths.PROGRAM / recipe).read_text("utf-8")
