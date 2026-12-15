"""Moodle session reuse in `moodle_direct.sign_in` (task 06, December 13, 2026).

A fake Moodle stands in for the host: it issues a session id on a correct sign-in POST and
renders the signed-in marker only for a valid session. No network, no browser.
"""

from types import SimpleNamespace

import pytest

from musai.automation import moodle_direct as md

HOST = "virtual3.uach.mx"
ORIGIN = f"https://{HOST}"


class FakeMoodle:
    def __init__(self, passwords):
        self.passwords = dict(passwords)  # username -> current password
        self.valid: dict[str, str] = {}   # session id -> username
        self.logins = 0

    def sign_in(self, username, password):
        if self.passwords.get(username) != password:
            return None
        self.logins += 1
        sid = f"s{self.logins}"
        self.valid[sid] = username
        return sid


class Response:
    def __init__(self, status=200):
        self.status, self.ok = status, status < 400


class Context:
    def __init__(self, server):
        self.server, self.jar = server, {}

    def add_cookies(self, cookies):
        for cookie in cookies:
            self.jar[cookie["name"]] = cookie["value"]

    def cookies(self, url=None):
        return [{"name": n, "value": v, "domain": HOST, "path": "/"} for n, v in self.jar.items()]

    def clear_cookies(self):
        self.jar.clear()


class Locator:
    def __init__(self, n, action="", value=""):
        self.n, self.action, self.value = n, action, value

    def count(self):
        return self.n

    def evaluate(self, _script):
        return self.action

    def locator(self, _selector):
        return Locator(1, value="token")

    def input_value(self):
        return self.value


class Page:
    def __init__(self, server):
        self.context = Context(server)
        self.url = "about:blank"
        self.request = SimpleNamespace(post=self._post)

    def route(self, *_args):
        pass

    def goto(self, url, **_kw):
        self.url = url
        self.visits = getattr(self, "visits", []) + [url]
        return Response()

    def _post(self, url, form=None, **_kw):
        sid = self.context.server.sign_in(form["username"], form["password"])
        if sid:
            self.context.jar["MoodleSession"] = sid
        return Response(303)

    def locator(self, selector):
        signed = self.context.jar.get("MoodleSession") in self.context.server.valid
        if "logintoken" in selector:
            return Locator(int(self.url == ORIGIN + "/login/index.php"), action=ORIGIN + "/login/index.php")
        if "logout.php" in selector:
            return Locator(int(signed and self.url.split("?")[0] in (ORIGIN + "/my/courses.php",
                                                                     ORIGIN + "/course/view.php")))
        return Locator(0)


def who(username="profesor.a", password="right"):
    return SimpleNamespace(username=username, password=password)


@pytest.fixture
def server():
    md.stats.clear()
    return FakeMoodle({"profesor.a": "right", "colleague": "theirs"})


def test_a_second_job_reuses_the_session(server):
    md.sign_in(Page(server), host=HOST, identity=who())
    second = Page(server)
    assert md.sign_in(second, host=HOST, identity=who()) == ORIGIN
    assert server.logins == 1
    assert md.stats["reused"] == 1 and second.context.jar["MoodleSession"] == "s1"


def test_another_account_never_receives_the_cookies(server):
    md.sign_in(Page(server), host=HOST, identity=who())
    other = Page(server)
    md.sign_in(other, host=HOST, identity=who("colleague", "theirs"))
    assert server.logins == 2
    assert server.valid[other.context.jar["MoodleSession"]] == "colleague"


def test_a_changed_password_signs_in_again(server):
    md.sign_in(Page(server), host=HOST, identity=who())
    server.passwords["profesor.a"] = "new"
    md.sign_in(Page(server), host=HOST, identity=who(password="new"))
    assert server.logins == 2 and md.stats["reused"] == 0


def test_an_expired_moodle_session_falls_back_to_a_normal_sign_in(server):
    md.sign_in(Page(server), host=HOST, identity=who())
    server.valid.clear()  # Moodle ended the session on its side
    page = Page(server)
    md.sign_in(page, host=HOST, identity=who())
    assert server.logins == 2 and md.stats["reuse_failed"] == 1
    assert page.context.jar["MoodleSession"] == "s2"


def test_fresh_never_shares_the_cached_session(server):
    md.sign_in(Page(server), host=HOST, identity=who())
    page = Page(server)
    md.sign_in(page, host=HOST, identity=who(), fresh=True)
    assert server.logins == 2 and page.context.jar["MoodleSession"] == "s2"


def test_idle_sessions_expire(server, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: clock[0])
    md.sign_in(Page(server), host=HOST, identity=who())
    clock[0] += md.SESSION_IDLE_S + 1
    md.sign_in(Page(server), host=HOST, identity=who())
    assert server.logins == 2 and md.stats["reused"] == 0


def test_sessions_have_a_hard_age_limit_even_when_used(server, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: clock[0])
    md.sign_in(Page(server), host=HOST, identity=who())
    for _ in range(5):  # used every 15 minutes, never idle long enough to expire
        clock[0] += 15 * 60
        md.sign_in(Page(server), host=HOST, identity=who())
    assert clock[0] - 1000.0 > md.SESSION_MAX_S
    assert server.logins == 2


def test_a_wrong_password_caches_nothing(server):
    with pytest.raises(md.MoodleSourceError):
        md.sign_in(Page(server), host=HOST, identity=who(password="wrong"))
    assert md._sessions == {}


def test_forget_by_account_and_by_host(server):
    md.sign_in(Page(server), host=HOST, identity=who())
    md.sign_in(Page(server), host=HOST, identity=who("colleague", "theirs"))
    assert md.forget(username="Profesor.A") == 1
    md.sign_in(Page(server), host=HOST, identity=who())
    assert server.logins == 3
    assert md.forget(host=HOST) == 2 and md._sessions == {}


def test_saving_or_deleting_a_credential_ends_the_cached_session(server):
    from musai import professors

    md.sign_in(Page(server), host=HOST, identity=who())
    professors._forget_sessions("profesor.a")
    md.sign_in(Page(server), host=HOST, identity=who())
    assert server.logins == 2


def test_a_reused_session_is_checked_on_the_course_page_itself(server):
    """One page load instead of two: the course page proves the session and stays open."""
    md.open_course(Page(server), host=HOST, idc="162", identity=who())
    page = Page(server)
    assert md.open_course(page, host=HOST, idc="162", identity=who()) == ORIGIN
    assert page.visits == [ORIGIN + "/course/view.php?id=162"]
    assert server.logins == 1 and md.stats["reused"] == 1


def test_a_lean_session_skips_images_fonts_and_media(server):
    page = Page(server)
    handlers = []
    page.route = lambda _pattern, handler: handlers.append(handler)
    md.sign_in(page, host=HOST, identity=who(), lean=True)
    outcomes = []
    for url, kind in ((ORIGIN + "/theme/image.php/logo", "image"), (ORIGIN + "/theme/font.php/x", "font"),
                      (ORIGIN + "/course/view.php?id=1", "document"), ("https://cdn.example/x.js", "script")):
        route = SimpleNamespace(request=SimpleNamespace(url=url, resource_type=kind),
                                abort=lambda: outcomes.append("abort"), continue_=lambda: outcomes.append("go"))
        handlers[0](route)
    assert outcomes == ["abort", "abort", "go", "abort"]
