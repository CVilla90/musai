"""One owner's sequential browser session; verification contexts are never reused."""
from contextlib import contextmanager

from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.sega import _login, sega_context
from musai.config import settings


@contextmanager
def sega_session(*, headless=True):
    """Own browser resources and authenticate once. Contains no grade-write action."""
    if not settings.sega_username or not settings.sega_password:
        raise RuntimeError('SEGA credentials are missing.')
    ensure_subprocess_capable_loop()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        context = sega_context(browser, saving=True)
        try:
            page = context.new_page()
            _login(page, settings.sega_base_url, settings.sega_username, settings.sega_password)
            yield browser, context, page
        finally:
            try:
                context.close()
            finally:
                browser.close()
