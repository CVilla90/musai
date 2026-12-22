"""The desktop app's database: created on the first start, copied every day, updated safely.

A new computer gets the current tables at once and is marked as up to date. After an app update the
migrations run on the professor's file, with a copy taken first and put back if anything fails.
"""

import logging
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from musai import paths

DAILY_COPIES = 7
UPDATE_COPIES = 2
_log = logging.getLogger("uvicorn.error")


class DatabaseProblem(RuntimeError):
    """The app can't start on this database. The message says what the professor can do."""


class DatabaseDamaged(DatabaseProblem):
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


def _revision(file: Path) -> str:
    """The migration this file is at. A file that is not a whole MUS+AI database is refused."""
    try:
        with closing(sqlite3.connect(file)) as connection:
            if connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise DatabaseDamaged
            row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    except (sqlite3.DatabaseError, DatabaseDamaged):
        row = None
    if not row:
        raise DatabaseDamaged("MUS+AI's data file on this computer is damaged. "
                              "The daily copies are in the database_copies folder.")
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
    try:
        command.upgrade(_alembic(paths.DATABASE), "head")
    except Exception as error:
        _log.exception("database update failed; putting the copy back")
        engine.dispose()
        _remove(paths.DATABASE)
        _copy(copy, paths.DATABASE)
        raise DatabaseProblem("The update could not be applied to MUS+AI's data on this computer. "
                              "Nothing was lost: the data is as it was before the update.") from error
    _keep_newest("before-update-*.db", UPDATE_COPIES)


def prepare() -> None:
    """Leave the database ready to use. Called once, before the app serves its first page."""
    if not paths.DATABASE.exists():
        _create()
        return
    revision = _revision(paths.DATABASE)
    if revision != head():
        if not _known(revision):
            raise DatabaseTooNew("MUS+AI's data on this computer was saved by a newer version. "
                                 "Install the latest version to open it.")
        _update(revision)
    daily_copy()
