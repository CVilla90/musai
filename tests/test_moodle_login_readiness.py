"""Login follows authenticated elements, never background network activity. Offline only."""
import pytest

from musai.automation import moodle_export as E


class Locator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector
        self.first = self

    def count(self):
        return int(self.page.authenticated) if self.selector == 'a.submit-info' else 1

    def wait_for(self, **kw):
        self.page.waits.append((self.selector, kw))
        if self.selector == 'a.submit-info' and not self.page.authenticated:
            raise E.PWTimeout('No authenticated tiles')

    def fill(self, value, **kw):
        pass

    def click(self, **kw):
        self.page.authenticated = self.page.login_succeeds


class Page:
    def __init__(self, *, authenticated=False, login_succeeds=True):
        self.authenticated, self.login_succeeds = authenticated, login_succeeds
        self.waits = []

    def goto(self, *args, **kw):
        pass

    def locator(self, selector):
        return Locator(self, selector)

    def get_by_placeholder(self, selector):
        return self.locator(selector)

    def get_by_role(self, *args, **kw):
        return self.locator('login button')

    def wait_for_load_state(self, *args, **kw):
        raise AssertionError('Login must not wait for unrelated network requests')


def test_login_waits_for_course_tiles_instead_of_network_idle():
    page = Page()
    E._login_campusvirtual(page, 'https://example.test', 'synthetic', 'fake')
    assert page.authenticated
    assert page.waits[-1] == ('a.submit-info', {'state': 'attached', 'timeout': 30000})


def test_existing_authentication_does_not_submit_credentials():
    page = Page(authenticated=True, login_succeeds=False)
    E._login_campusvirtual(page, 'https://example.test', 'synthetic', 'fake')
    assert page.authenticated and len(page.waits) == 1


def test_login_without_authenticated_tiles_refuses(monkeypatch):
    page = Page(login_succeeds=False)
    monkeypatch.setattr(E, '_shot', lambda *args: None)
    # The password form is still there: the account was turned down.
    with pytest.raises(E.SignInRefused, match='did not accept'):
        E._login_campusvirtual(page, 'https://example.test', 'synthetic', 'fake')
    # Signed in, but nothing to show: that says nothing about the password.
    real = page.locator
    page.locator = lambda selector: type('Gone', (), {'count': lambda self: 0})() if 'password' in selector and 'visible' in selector else real(selector)
    with pytest.raises(RuntimeError, match='no course tiles') as told:
        E._login_campusvirtual(page, 'https://example.test', 'synthetic', 'fake')
    assert not isinstance(told.value, E.SignInRefused)
