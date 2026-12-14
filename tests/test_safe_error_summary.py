"""The one-line browser failure written to the hosting logs must never carry Moodle secrets."""

from musai.automation._log import safe_summary


class Error(Exception):
    """Named like Playwright's base error, which is what the cloud runs raised."""


def test_a_missing_browser_is_named_without_the_install_banner_or_call_log():
    exc = Error("BrowserType.launch: Executable doesn't exist at /home/runner/workspace/.cache/"
                "ms-playwright/chromium_headless_shell-1148/chrome-linux/headless_shell\n"
                "╔════════════╗\n║ Looks like Playwright was just installed ║\n"
                "Call log:\n  - <launching> /home/runner/x --headless")
    line = safe_summary(exc)
    assert line.startswith("Error: BrowserType.launch: Executable doesn't exist at /home/runner/")
    assert "Call log" not in line and "<launching>" not in line and "\n" not in line


def test_session_keys_and_query_strings_are_hidden():
    exc = Error('page.goto: net::ERR_CONNECTION_RESET at https://virtual3.uach.mx/lib/ajax/'
                'service.php?sesskey=AbC123xyz&info=core_course_get_courses '
                '{"sesskey": "AbC123xyz"} sesskey=Zz9')
    line = safe_summary(exc)
    assert "AbC123xyz" not in line and "Zz9" not in line and "core_course_get_courses" not in line
    assert "net::ERR_CONNECTION_RESET at https://virtual3.uach.mx/lib/ajax/service.php?[query hidden]" in line


def test_long_messages_are_cut_and_empty_ones_still_name_the_error():
    assert len(safe_summary(Error("x" * 5000))) == 300
    assert safe_summary(Error()) == "Error"
