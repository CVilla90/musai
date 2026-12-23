"""Start the desktop app: ``python -m musai.desktop``, or the installed MUS+AI.

``--background`` starts it as an icon next to the clock, for starting with Windows.
"""

import multiprocessing
import os
import sys

os.environ["MUSAI_MODE"] = "desktop"  # before anything of MUS+AI is imported


def _write_logs() -> None:
    """A small log file. An installed app has no console, so stray prints go there too."""
    import logging
    from logging.handlers import RotatingFileHandler

    from musai import paths

    folder = paths.DATA / "logs"
    folder.mkdir(exist_ok=True)
    handler = RotatingFileHandler(folder / "musai.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    for noisy in ("httpx", "httpcore", "PIL", "asyncio", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if sys.stdout is None or sys.stderr is None:
        # Not the console text itself: it can name students, and this file may be sent for support.
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _leaving(*_) -> None:
    """The uninstaller keeps the professor's data, and must not leave Windows opening a missing app."""
    from musai.desktop import win

    win.start_with_windows(False)


def main() -> int:
    multiprocessing.freeze_support()
    from musai.desktop import selftest

    testing = selftest.wanted()
    if getattr(sys, "frozen", False):
        import velopack

        # First of all: the installer starts the program for a moment to say "installed" or "removing".
        # Updates wait for `install_waiting`, which knows that no other MUS+AI is open and working.
        velopack.App().set_auto_apply_on_startup(False).on_before_uninstall_fast_callback(_leaving).run()
    import truststore

    # Trust who Windows trusts: an antivirus or a campus network that inspects HTTPS puts its own authority there.
    truststore.inject_into_ssl()
    if testing:
        _write_logs()
        return selftest.run()
    from musai.desktop import win

    single = win.SingleInstance()
    if not single.first and single.show_the_other():
        return 0
    if win.WINDOWS and win.webview2_version() is None:
        win.message("MUS+AI needs Microsoft Edge WebView2, which this computer doesn't have. Install it from "
                    "https://go.microsoft.com/fwlink/p/?LinkId=2124703 and open MUS+AI again.")
        return 1
    from musai.desktop import window

    if window.FINISH_DELETING.exists():
        if not window.finish_deleting() and not window.forget_deleting():
            win.message("MUS+AI could not finish deleting its data on this computer. Restart it and open MUS+AI again.")
            return 1
    _write_logs()
    from musai.desktop import updates

    updates.install_waiting(sys.argv[1:])
    app = window.App(single, background="--background" in sys.argv[1:])
    app.run()
    app.leave()


if __name__ == "__main__":
    sys.exit(main())
