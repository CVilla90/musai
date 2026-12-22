from types import SimpleNamespace

import pytest

from musai.automation import sega_session as S


@pytest.mark.parametrize('login_fails', [False, True])
def test_session_authenticates_once_and_closes_resources_even_on_login_failure(monkeypatch, login_fails):
    events = []
    page = object()
    context = SimpleNamespace(new_page=lambda: page, route=lambda *_: None, close=lambda: events.append('close_context'))
    browser = SimpleNamespace(new_context=lambda: context, close=lambda: events.append('close_browser'))
    class Playwright:
        chromium = SimpleNamespace(launch=lambda **kw: browser)
        def __enter__(self): return self
        def __exit__(self, *args): events.append('close_playwright')
    def login(*args):
        events.append('login')
        if login_fails:
            raise RuntimeError('fake login failure')
    monkeypatch.setattr(S, 'sync_playwright', Playwright)
    monkeypatch.setattr(S, '_login', login)
    monkeypatch.setattr(S.settings, 'sega_username', 'fake-user')
    monkeypatch.setattr(S.settings, 'sega_password', 'fake-password')
    if login_fails:
        with pytest.raises(RuntimeError, match='fake login failure'):
            with S.sega_session():
                pytest.fail('Must not yield after a failed login')
    else:
        with S.sega_session() as resources:
            assert resources == (browser, context, page)
            assert events == ['login']
    assert events == ['login', 'close_context', 'close_browser', 'close_playwright']
