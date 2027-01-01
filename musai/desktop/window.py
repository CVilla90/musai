"""The desktop app itself: its window, the icon next to the clock, and the small "ask first" window.

Closing the window leaves MUS+AI running, so scheduled work can start; "Quit" in the icon's menu
ends it. The window shows a picture at once and loads the rest of the program behind it, because
the first start on a slow computer can take twenty seconds.
"""

import logging
import shutil
import threading
import time
from datetime import date
from pathlib import Path

import webview

from musai import paths
from musai.desktop import win

TITLE = "MUS+AI"
ICON = paths.PROGRAM / "musai" / "web" / "assets" / "tray-icon.png"
FINISH_DELETING = paths.DATA / "delete-me"
_log = logging.getLogger("uvicorn.error")

_OPENING = """<!doctype html><meta charset="utf-8"><title>MUS+AI</title><style>
body{{margin:0;height:100vh;display:grid;place-content:center;text-align:center;background:#18191a;color:#f4f1ea;
font:17px "Segoe UI",sans-serif}}h1{{font:700 40px "Segoe UI",sans-serif;letter-spacing:-.04em;margin:0 0 12px}}p{{margin:0 auto;max-width:34rem;line-height:1.5}}
svg{{width:64px;margin:0 auto 18px;color:#8fb9f0}}.working rect{{animation:g 1.5s ease-in-out infinite}}@keyframes g{{45%{{opacity:.22}}}}
@media(prefers-reduced-motion:reduce){{.working rect{{animation:none}}}}</style><div{working}>{logo}</div><h1>MUS+AI</h1>{text}"""
_LOGO = '<svg viewBox="0 0 40 40" fill="currentColor" aria-hidden="true">%s</svg>' % "".join(
    f'<rect x="16.4" y=".5" width="7.2" height="21" rx="3.6" transform="rotate({step * 36} 20 20)" style="animation-delay:{step * .15:.2f}s"/>'
    for step in range(10))


#: Pressing the page's own button also remembers it there, so the next time it opens like that at once.
PASS_THEME = """(theme => {
  if (document.documentElement.dataset.theme === theme) return;
  const button = document.querySelector(`[data-theme-choice="${theme}"]`);
  if (button) return button.click();
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("musai-theme", theme);
})("%s")"""


def _page(*lines: str, working: bool = False) -> str:
    """The logo and a few words. It moves only while something is on its way, never beside a problem."""
    from html import escape

    return _OPENING.format(logo=_LOGO, working=' class="working"' if working else "", text="".join(f"<p>{escape(line)}</p>" for line in lines))


def both(text: str, **params) -> tuple[str, str]:
    """Spanish and English, for problems found before MUS+AI can read the professor's language."""
    from musai import i18n

    return i18n.translate(text, "es", **params), i18n.translate(text, **params)


def _size() -> tuple[int, int]:
    """Comfortable on a big screen, and never bigger than a small laptop's."""
    _, _, width, height = win.desk() or (0, 0, 1240, 700)
    return min(1240, width - 20), min(860, height - 20)


def _corner(width: int, height: int) -> dict:
    """Bottom right of the main screen, just above the taskbar."""
    desk = win.desk()
    return {"x": desk[0] + desk[2] - width - 16, "y": desk[1] + desk[3] - height - 16} if desk else {}


class App:
    def __init__(self, single, *, background: bool = False):
        self.single, self.server, self.scheduler, self.icon, self.asking = single, None, None, None, None
        self.admin, self._pass_theme = None, ""
        self.quitting, self.delete, self._language = False, False, "es"
        self._ended = threading.Event()
        width, height = _size()
        webview.settings.update({"ALLOW_DOWNLOADS": True, "ALLOW_FILE_URLS": False, "OPEN_EXTERNAL_LINKS_IN_BROWSER": True})
        self.main = webview.create_window(
            TITLE, html=_page("Abriendo… / Opening…", working=True), width=width, height=height, min_size=(min(720, width), min(520, height)),
            hidden=background, background_color="#18191a", text_select=True, zoomable=True)
        self.main.events.closing += self._closing
        self.main.events.before_show += self._let_windows_shut_down
        self.main.events.before_show += self._allow_microphone

    # ── words ────────────────────────────────────────────────────────────────

    def say(self, text: str, **values) -> str:
        from musai import i18n

        return str(i18n.translate(text, self._language, **values))

    def _learn_language(self) -> None:
        from sqlmodel import Session

        from musai import i18n
        from musai.db import engine
        from musai.desktop import identity
        from musai.models import Professor

        who = identity.professor_id()
        with Session(engine) as sess:
            professor = sess.get(Professor, who) if who else None
        self._language = (professor.language if professor else None) or i18n.DEFAULT

    # ── life ─────────────────────────────────────────────────────────────────

    def run(self) -> None:
        """Blocks until the professor quits."""
        webview.start(self._start, gui="edgechromium", private_mode=False, storage_path=str(paths.DATA / "window"))
        self.quitting = True
        self._ended.set()
        if self.scheduler is not None:
            self.scheduler.stop()
        if self.icon is not None:
            self.icon.visible = False  # at once: an icon whose program ended stays there until the mouse touches it
            self.icon.stop()
        if self.server is not None:
            from musai.own_ai import door

            door.close()
            self.server.stop()
        if self.delete:
            self._delete_data()

    @staticmethod
    def leave() -> None:
        """End the program now. The normal way waits five more seconds for the window's library, with no
        window to see, and a click on MUS+AI's icon in that time seemed to do nothing."""
        logging.shutdown()
        win.end_program()

    def _start(self) -> None:
        from musai.desktop import database

        try:
            try:
                self._load()
            except database.DatabaseDamaged as problem:
                if not self._rescue(problem):
                    raise
                self._load()
        except database.DatabaseProblem as problem:
            self.main.load_html(_page(*both(str(problem)), str(paths.DATA)))
            self.main.show()
            return
        except Exception:
            _log.exception("MUS+AI could not start")
            self.main.load_html(_page(
                *both("MUS+AI could not start. Restart the computer and try again. If it keeps happening, send us this file:"),
                str(paths.DATA / "logs" / "musai.log")))
            self.main.show()
            return
        threading.Thread(target=self._look_after, name="musai-second-start", daemon=True).start()

    def _rescue(self, problem) -> bool:
        """Offer the newest copy of the data. True when the professor accepted and it is in place."""
        from musai.desktop import database

        copy = database.newest_copy()
        if copy is None:
            return False
        file, day = copy
        self.main.load_html(_page(*both(str(problem))))
        self.main.show()
        question = both("Open the copy from {day} instead? What you did after that day is not in it. The file that can't be opened is kept.",
                        day=f"{day:%d/%m/%Y}")
        if not self.main.create_confirmation_dialog(TITLE, "\n\n".join(question)):
            return False
        database.rescue(file)
        return True

    def _load(self) -> None:
        from musai.desktop import account, checkup, control, database, keys
        from musai.desktop.server import Server

        # Also done by the web app, which finds nothing left to do. Here its messages reach the window.
        database.prepare()
        checkup.use_own_folder()
        keys.load()
        from musai.desktop import identity
        from musai.desktop.scheduler import Scheduler
        from musai.web.app import app

        self.server = Server()
        self.server.start(app)
        self._learn_language()
        self.main.load_url(self.server.door)
        self.scheduler = control.scheduler = Scheduler(identity.professor_id, ask=self.ask, stop_asking=self.stop_asking)
        control.quit_app, control.show = self.quit, self.show
        control.open_admin, control.close_admin = self.open_admin, self.close_admin
        threading.Thread(target=account.keep_checking, args=(self._ended,), name="musai-check-in", daemon=True).start()
        self._show_icon()
        self._open_to_own_ai()
        threading.Thread(target=self.scheduler.run, name="musai-scheduler", daemon=True).start()

    @staticmethod
    def _open_to_own_ai() -> None:
        """Only if the professor left it on. A problem here never keeps MUS+AI from opening."""
        from musai.own_ai import door

        try:
            door.begin()
        except Exception as error:
            _log.error("the connection for the professor's own AI did not open (%s)", type(error).__name__)

    def _show_icon(self) -> None:
        import pystray
        from PIL import Image

        self.icon = pystray.Icon(TITLE, Image.open(ICON), TITLE, pystray.Menu(
            pystray.MenuItem(lambda _: self.say("Open MUS+AI"), lambda: self.show(), default=True),
            pystray.MenuItem(lambda _: self.say("Quit"), lambda: self.quit())))
        self.icon.run_detached()

    def show(self) -> None:
        self.main.show()
        win.bring_forward(self.main.native.Handle.ToInt64())

    def open_admin(self, address: str, theme: str = "") -> None:
        """In a window of its own: it is a web page from the server, and must not share the app's. It opens in
        `theme`, the app's: each website keeps its own in the window. A theme chosen there afterwards stays."""
        self._pass_theme = theme if theme in ("light", "dark", "campus") else ""
        if self.admin is not None:
            self.admin.load_url(address)
            self.admin.restore()
            self.admin.show()
            return
        width, height = _size()
        self.admin = webview.create_window(f"{TITLE} · Admin", address, width=width, height=height,
                                           background_color="#18191a" if self._pass_theme == "dark" else "#FFFFFF")
        self.admin.events.closed += self._admin_closed
        self.admin.events.loaded += self._dress_admin

    def _dress_admin(self) -> None:
        theme, self._pass_theme = self._pass_theme, ""
        if theme and self.admin is not None:
            self.admin.evaluate_js(PASS_THEME % theme)

    def close_admin(self) -> None:
        if self.admin is not None:
            self.admin.destroy()

    def _admin_closed(self) -> None:
        self.admin = None

    def _look_after(self) -> None:
        """Show the window when MUS+AI is opened again, and keep the daily database copy while it
        stays open for days."""
        from musai.desktop import database

        copied = date.today()
        while not self.quitting:
            if self.single.asked_to_show(2) and not self.quitting:
                self.show()
                self.single.shown()
            if date.today() != copied:
                copied = date.today()
                try:
                    database.daily_copy()
                except Exception as error:  # a full disk: tomorrow's try, or the next start's, may work
                    _log.warning("today's database copy failed (%s)", type(error).__name__)

    def _closing(self):
        """Closing hides the window. Only Quit, or Windows shutting down, ends the program."""
        if self.quitting or self.icon is None:
            return True
        self.main.hide()
        threading.Thread(target=self._tell_once, name="musai-tray-note", daemon=True).start()
        return False

    def _let_windows_shut_down(self) -> None:
        """Hiding instead of closing reads, to Windows, as "don't shut down". Only the X means hide."""
        def closing(_, event):
            if str(event.CloseReason) == "WindowsShutDown":
                event.Cancel = False

        self.main.native.FormClosing += closing

    def _allow_microphone(self) -> None:
        """The chat's microphone button, on MUS+AI's own pages only. Without this, the window asks about
        "127.0.0.1", and a No given there can't be taken back in the app. Windows keeps its own switch."""
        def asked(_, request):
            if str(request.PermissionKind) == "Microphone" and self.server is not None and str(request.Uri).startswith(self.server.address + "/"):
                request.State = type(request.State).Allow

        def ready(browser, event):
            if event.IsSuccess:
                browser.CoreWebView2.PermissionRequested += asked

        self.main.native.webview.CoreWebView2InitializationCompleted += ready

    def _tell_once(self) -> None:
        from musai.desktop import preferences

        if not preferences.read()["tray_told"]:
            self.icon.notify(self.say("MUS+AI is still open here, so scheduled work can start. To close it, right-click this icon and choose Quit."), TITLE)
            preferences.save(tray_told=True)

    def quit(self, *, delete: bool = False) -> None:
        if not delete and self._working() and not self._sure():
            return
        self.quitting, self.delete = True, delete

        def close():
            time.sleep(1.5 if delete else 0)  # let the goodbye page arrive
            self.stop_asking()
            self.close_admin()  # one window left open would keep the whole program running
            self.main.destroy()

        threading.Thread(target=close, name="musai-quit", daemon=True).start()

    @staticmethod
    def _working() -> bool:
        from musai.desktop import control

        return control.working()

    def _sure(self) -> bool:
        self.show()
        return bool(self.main.create_confirmation_dialog(
            TITLE, self.say("MUS+AI is working in Moodle now. If you quit, that work stops halfway. Quit anyway?")))

    # ── asking first ─────────────────────────────────────────────────────────

    def ask(self) -> None:
        """The small window, in the corner, without taking the keyboard from the professor."""
        self.stop_asking()
        width, height = 440, 380
        window = webview.create_window(TITLE, f"{self.server.address}/desktop/ask", width=width, height=height,
                                       on_top=True, focus=False, background_color="#18191a", **_corner(width, height))
        window.events.loaded += lambda: self._after_answer(window)
        window.events.closed += lambda: self._closed_unanswered(window)
        self.asking = window

    def _after_answer(self, window) -> None:
        if (window.get_current_url() or "").endswith("/desktop/ask/done"):
            self.stop_asking()

    def _closed_unanswered(self, window) -> None:
        if self.asking is window:  # closed with the X: the same as "Later"
            self.asking = None
            self.scheduler.later()

    def stop_asking(self) -> None:
        window, self.asking = self.asking, None
        if window is not None:
            try:
                window.destroy()
            except Exception as error:  # already closed by the professor
                _log.info("the small window was already closed (%s)", type(error).__name__)

    # ── leaving ──────────────────────────────────────────────────────────────

    def _delete_data(self) -> None:
        from musai.db import engine, ro_engine
        from musai.desktop import keys

        FINISH_DELETING.touch()
        keys.forget_all()
        win.start_with_windows(False)
        time.sleep(1)
        engine.dispose()
        ro_engine.dispose()
        logging.shutdown()
        finish_deleting()


def forget_deleting(folder: Path = paths.DATA) -> bool:
    """Drop the mark when only the window's or a log's locked files are left. Kept, a later start would delete
    what the professor had saved since. False while the database itself is still there."""
    if any(folder.glob("musai.db*")):
        return False
    (folder / FINISH_DELETING.name).unlink(missing_ok=True)
    return True


#: Everything MUS+AI creates in its data folder. Only these are ever deleted.
OURS = ("musai.db*", "database_copies", "screenshots", "backups", "course_backups", "downloads", "uploads",
        ".musai-cache", "updates", "browsers", "window", "logs", "port.txt")


def finish_deleting(folder: Path = paths.DATA, seconds: float = 15) -> bool:
    """Delete everything this app saved, and nothing else in the folder. The window's own files can
    stay locked for a few seconds; if any remain, the mark stays too and the next start finishes.
    True when nothing of ours is left."""
    until = time.monotonic() + seconds
    while True:
        for entry in [entry for name in OURS for entry in folder.glob(name)]:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                try:
                    entry.unlink()
                except OSError:
                    pass
        left = [entry for name in OURS for entry in folder.glob(name)]
        if not left:
            (folder / FINISH_DELETING.name).unlink(missing_ok=True)
            return True
        if time.monotonic() > until:
            return False
        time.sleep(0.5)
