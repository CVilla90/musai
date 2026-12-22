"""Where MUS+AI runs, and where it keeps its files.

One program, three modes, chosen by the MUSAI_MODE environment variable before anything else is
imported:

* ``dev`` (the default): the whole app from the project folder, as always.
* ``desktop``: the Windows app a professor installs. No admin pages and no WhatsApp webhook.
* ``cloud``: the small web app. No courses, no browser, no student data.

Everything the program writes goes under `DATA`. In an installed app the program's own folder is
replaced by each update and deleted by the uninstaller, so nothing may be saved there: `DATA` is a
separate folder in the professor's Windows profile. In the other modes it is the project folder.

Read from the environment only, never from `.env`: this module decides whether `.env` is read.
"""

import os
from pathlib import Path

DEV, DESKTOP, CLOUD = "dev", "desktop", "cloud"
MODES = (DEV, DESKTOP, CLOUD)

#: The folder that holds `musai/`, `docs/help/` and `alembic/`. Read-only in an installed app.
PROGRAM = Path(__file__).resolve().parent.parent

#: Not "MUSAI": the installer owns a folder named after the program and deletes it whole.
DESKTOP_FOLDER = "MUSAI-data"


def _mode() -> str:
    mode = (os.environ.get("MUSAI_MODE") or DEV).strip().lower()
    if mode not in MODES:
        raise RuntimeError(f"MUSAI_MODE must be one of {', '.join(MODES)}, not {mode!r}.")
    return mode


def _data(mode: str) -> Path:
    if mode != DESKTOP:
        return PROGRAM
    chosen = os.environ.get("MUSAI_DATA_DIR")
    if chosen:
        folder = Path(chosen).resolve()
    else:
        local = os.environ.get("LOCALAPPDATA")
        folder = (Path(local) if local else Path.home() / ".local" / "share") / DESKTOP_FOLDER
    if folder == PROGRAM or PROGRAM in folder.parents:
        raise RuntimeError("The data folder can't be inside the program's folder: updates replace it.")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


MODE = _mode()
DATA = _data(MODE)

SCREENSHOTS = DATA / "screenshots"
#: Undo files a write leaves behind (dates, sections, recovery windows).
UNDO = DATA / "backups"
#: Whole-course Moodle archives (.mbz).
COURSE_BACKUPS = DATA / "course_backups"
DOWNLOADS = DATA / "downloads"
UPLOADS = DATA / "uploads"
CACHE = DATA / ".musai-cache"
#: A new version of the desktop app, downloaded and checked, before it is installed.
UPDATES = DATA / "updates"
#: The desktop app's own database and its daily copies.
DATABASE = DATA / "musai.db"
DATABASE_COPIES = DATA / "database_copies"
