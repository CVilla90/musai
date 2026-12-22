"""What the pages may ask of the running program. `window.py` fills these in; in tests and before
the window exists they do nothing."""

from collections.abc import Callable

scheduler = None
#: Brings the window to the front, after the sign-in in the browser.
show: Callable[[], None] = lambda: None
#: Opens the cloud's Admin in a window of its own. Only the owner's app has the button.
open_admin: Callable[[str], None] = lambda address: None
#: Close the program. `delete=True` also removes everything it saved on this computer.
quit_app: Callable[..., None] = lambda *, delete=False: None


def waiting() -> list:
    """Scheduled tasks that wait for the professor's answer, for the home page."""
    return scheduler.waiting() if scheduler is not None else []
