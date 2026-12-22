"""The desktop app's database: created on the first start, copied every day, updated safely.

A new computer gets the current tables at once and is marked as up to date. After an app update the
migrations run on a copy of the professor's file, which takes its place only when they all worked: a start cut off
at any moment (Quit, no battery) leaves the data as it was. If the file is ever missing or damaged, `rescue` opens
the newest whole copy, and only when the professor says so.
"""

import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from musai import paths

DAILY_COPIES = 7
UPDATE_COPIES = 2
BUSY_WAIT_S = 20
_log = logging.getLogger("uvicorn.error")


class DatabaseProblem(RuntimeError):
    """The app can't start on this database. The message says what the professor can do."""


class DatabaseDamaged(DatabaseProblem):
    """Damaged or missing: `rescue` can open the newest copy instead."""


class DatabaseBusy(DatabaseProblem):
    pass


class DatabaseTooNew(DatabaseProblem):
    pass


def _url(file: Path) -> str:
    return f"sqlite:///{file.as_posix()}"


def _alembic(file: Path):
    from alembic.config import Config

    # Built here rather than read from alembic.ini, whose logging section would silence the server.
    config = Config()
    config.set_main_option("script_location", str(paths.PROGRAM / "alembic").replace("%", "%%"))
    config.attributes["url"] = _url(file)
    return config


def head() -> str:
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(_alembic(paths.DATABASE)).get_current_head()


def _known(revision: str) -> bool:
    from alembic.script import ScriptDirectory
    from alembic.util import CommandError

    try:
        return ScriptDirectory.from_config(_alembic(paths.DATABASE)).get_revision(revision) is not None
    except CommandError:
        return False


def _busy(error: sqlite3.Error) -> bool:
    """Another program (an antivirus, a backup) holds the file now. That says nothing about the data in it."""
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR,
                    sqlite3.SQLITE_PERM)


def _revision(file: Path, *, wait: float = BUSY_WAIT_S) -> str:
    """The migration this file is at. A file that is not a whole MUS+AI database is refused."""
    until = time.monotonic() + wait
    while True:
        try:
            with closing(sqlite3.connect(file)) as connection:
                whole = connection.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
                row = connection.execute("SELECT version_num FROM alembic_version").fetchone() if whole else None
        except sqlite3.DatabaseError as error:
            if _busy(error):
                if time.monotonic() < until:
                    time.sleep(0.5)
                    continue
                raise DatabaseBusy("Another program is using MUS+AI's data file, for example an antivirus or a backup. "
                                   "Wait a minute and open MUS+AI again.") from error
            row = None
        if not row:
            raise DatabaseDamaged("MUS+AI's data file on this computer is damaged.")
        return row[0]


def _remove(file: Path) -> None:
    for name in (file, Path(f"{file}-wal"), Path(f"{file}-shm")):
        name.unlink(missing_ok=True)


def _copy(source: Path, target: Path) -> Path:
    """A whole copy, even while the app is writing. `target` appears only once it is complete."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    partial.unlink(missing_ok=True)
    with closing(sqlite3.connect(source)) as origin, closing(sqlite3.connect(partial)) as copy:
        origin.backup(copy)
        # The copy inherits write-ahead mode; as one plain file it can be moved or opened anywhere.
        copy.execute("PRAGMA journal_mode=DELETE")
    os.replace(partial, target)
    return target


def _keep_newest(pattern: str, count: int) -> None:
    copies = sorted(paths.DATABASE_COPIES.glob(pattern), key=lambda file: (file.stat().st_mtime, file.name))
    for old in copies[:-count]:
        old.unlink(missing_ok=True)


def daily_copy(today: date | None = None) -> Path | None:
    """Today's copy, once a day. Returns it when it was made now."""
    target = paths.DATABASE_COPIES / f"musai-{(today or date.today()).isoformat()}.db"
    if target.exists():
        return None
    _copy(paths.DATABASE, target)
    _keep_newest("musai-*.db", DAILY_COPIES)
    return target


def _create() -> None:
    from alembic import command
    from sqlalchemy.pool import NullPool
    from sqlmodel import SQLModel, create_engine

    import musai.models  # noqa: F401  (fills the table list)

    # Built under another name, so a start cut off halfway never leaves half a database.
    new = paths.DATABASE.with_name(paths.DATABASE.name + ".new")
    _remove(new)
    engine = create_engine(_url(new), poolclass=NullPool)
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    command.stamp(_alembic(new), "head")
    os.replace(new, paths.DATABASE)


def _update(revision: str) -> None:
    from alembic import command

    from musai.db import engine

    copy = _copy(paths.DATABASE, paths.DATABASE_COPIES / f"before-update-{revision}.db")
    os.utime(copy)
    new = paths.DATABASE.with_name(paths.DATABASE.name + ".new")
    try:
        _remove(new)
        _copy(paths.DATABASE, new)
        command.upgrade(_alembic(new), "head")
        _revision(new)
        engine.dispose()
        _one_file(new)
        _one_file(paths.DATABASE)
        _swap(new, paths.DATABASE)
    except Exception as error:
        _log.exception("database update failed; the data was not touched")
        _remove(new)
        raise DatabaseProblem("The update could not be applied to MUS+AI's data on this computer. "
                              "Nothing was lost: the data is as it was before the update.") from error
    _keep_newest("before-update-*.db", UPDATE_COPIES)


def _one_file(file: Path) -> None:
    """Everything in the database file itself: a write-ahead file left next to it would be read into the next one."""
    with closing(sqlite3.connect(file)) as connection:
        if connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise sqlite3.OperationalError("the database is in use")


def _swap(new: Path, old: Path) -> None:
    """Put `new` in `old`'s place, trying for a while: Windows refuses while another program looks at the file."""
    until = time.monotonic() + BUSY_WAIT_S
    while True:
        try:
            os.replace(new, old)
            return
        except PermissionError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.5)


def newest_copy() -> tuple[Path, date] | None:
    """The newest copy that opens, and its day. A copy made by a newer version doesn't count."""
    if not paths.DATABASE_COPIES.is_dir():
        return None
    for file in sorted(paths.DATABASE_COPIES.glob("*.db"), key=lambda file: file.stat().st_mtime, reverse=True):
        try:
            if _known(_revision(file, wait=0)):
                return file, datetime.fromtimestamp(file.stat().st_mtime).date()
        except DatabaseProblem:
            continue
    return None


def rescue(copy: Path) -> None:
    """Use this copy as the data file. The file that could not be opened stays next to it, for support."""
    if paths.DATABASE.exists():
        kept = paths.DATABASE.with_name(f"musai-damaged-{datetime.now():%Y-%m-%d-%H%M%S}.db")
        _swap(paths.DATABASE, kept)
    _remove(paths.DATABASE)  # a write-ahead file without its database would be read into the copy
    _copy(copy, paths.DATABASE)


def prepare() -> None:
    """Leave the database ready to use. Called once, before the app serves its first page."""
    if not paths.DATABASE.exists():
        if newest_copy():  # never an empty MUS+AI in place of a professor's work
            raise DatabaseDamaged("MUS+AI's data file on this computer is missing.")
        _create()
        return
    revision = _revision(paths.DATABASE)
    if revision != head():
        if not _known(revision):
            raise DatabaseTooNew("MUS+AI's data on this computer was saved by a newer version. "
                                 "Install the latest version to open it.")
        _update(revision)
    try:
        daily_copy()
    except (OSError, sqlite3.Error) as error:  # a full disk, or a copy an antivirus holds: tomorrow's may work
        _log.warning("today's database copy failed (%s)", type(error).__name__)
