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


def main() -> int:
    multiprocessing.freeze_support()
    from musai.desktop import win

    single = win.SingleInstance()
    if not single.first:
        single.wake_the_other()
        return 0
    if win.WINDOWS and win.webview2_version() is None:
        win.message("MUS+AI needs Microsoft Edge WebView2, which this computer doesn't have. Install it from "
                    "https://go.microsoft.com/fwlink/p/?LinkId=2124703 and open MUS+AI again.")
        return 1
    from musai.desktop import window

    if window.FINISH_DELETING.exists():
        window.finish_deleting()
    _write_logs()
    window.App(single, background="--background" in sys.argv[1:]).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
