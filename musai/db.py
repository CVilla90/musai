from sqlalchemy import event
from sqlmodel import create_engine, Session, SQLModel

from musai import paths
from musai.config import settings

_SQLITE = settings.database_url.startswith("sqlite")

_DESKTOP = paths.MODE == paths.DESKTOP and _SQLITE

# `timeout`: the seconds a page or job waits for another one's write.
_connect_args = {"check_same_thread": False, "timeout": 30} if _SQLITE else {}

# expire_on_commit=False keeps ORM objects usable after session.close()
# so that Jinja2 templates can render them after the with-block exits.
_session_kwargs: dict = {"expire_on_commit": False}

# App engine — full read/write (cockpit + local runner)
# On Replit, DATABASE_URL is injected automatically for the native Postgres.
engine = create_engine(
    settings.database_url,
    echo=False,
    hide_parameters=True,  # an error in a log names the query, never the student in it
    pool_pre_ping=not _SQLITE,
    connect_args=_connect_args,
)

if _DESKTOP:
    @event.listens_for(engine, "connect")
    def _write_ahead(connection, _record):
        """Pages keep reading while a job writes. The daily copy (musai/desktop/database.py)
        includes what is still in the write-ahead file."""
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")


# Read-only engine — SUSAI process only.
# On Postgres (prod): connects as susai_ro with restricted grants.
# On SQLite (local dev): same file, role enforcement skipped.
ro_engine = create_engine(
    settings.database_url_readonly,
    echo=False,
    hide_parameters=True,  # an error in a log names the query, never the student in it
    pool_pre_ping=not _SQLITE,
    connect_args=_connect_args,
)


def init_db() -> None:
    """Create all tables if they don't exist (SQLite dev only; prod uses Alembic)."""
    import musai.models  # noqa: F401 — ensure metadata is populated
    if _SQLITE:
        SQLModel.metadata.create_all(engine)


def get_session():
    with Session(engine, **_session_kwargs) as session:
        yield session


def get_ro_session():
    with Session(ro_engine, **_session_kwargs) as session:
        yield session
