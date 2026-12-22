"""The desktop app's own database (`musai/desktop/database.py`)."""

import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect
from sqlmodel import SQLModel

import musai.models  # noqa: F401
from musai import paths
from musai.desktop import database

#: The migration each released desktop version shipped with. Add one line per release: the test
#: below then proves that version's data still updates. Nothing is released yet: this one, from
#: December 13, 2026, stands in as an older database.
RELEASED = ("a3b4c5d6e7f8",)


@pytest.fixture(autouse=True)
def data(monkeypatch, tmp_path):
    folder = tmp_path / "José 100% #1"
    folder.mkdir()
    monkeypatch.setattr(paths, "DATABASE", folder / "musai.db")
    monkeypatch.setattr(paths, "DATABASE_COPIES", folder / "database_copies")
    return folder


def shape(file):
    engine = create_engine(database._url(file))
    try:
        look = inspect(engine)
        return {table: ({column["name"]: column["nullable"] for column in look.get_columns(table)},
                        look.get_pk_constraint(table)["constrained_columns"])
                for table in look.get_table_names() if table != "alembic_version"}
    finally:
        engine.dispose()


def names(folder):
    return sorted(file.name for file in folder.iterdir()) if folder.is_dir() else []


def put(file, name="Ana Núñez"):
    with closing(sqlite3.connect(file)) as connection, connection:
        connection.execute("INSERT INTO usage_grant (actor, micro_usd, granted_by, note, created_at) "
                           "VALUES (?, 1, 'x', '', '2026-12-21 00:00:00')", (name,))


def read(file):
    with closing(sqlite3.connect(file)) as connection:
        return [row[0] for row in connection.execute("SELECT actor FROM usage_grant")]


def test_a_new_computer_gets_every_table_and_is_up_to_date(data):
    database.prepare()
    assert set(shape(paths.DATABASE)) == set(SQLModel.metadata.tables)
    assert database._revision(paths.DATABASE) == database.head()
    assert names(data) == ["musai.db"]
    put(paths.DATABASE)
    database.prepare()  # the second start keeps the data and makes the day's copy
    assert read(paths.DATABASE) == ["Ana Núñez"] == read(paths.DATABASE_COPIES / f"musai-{date.today()}.db")


def test_a_first_start_that_was_cut_off_begins_again(data):
    (data / "musai.db.new").write_bytes(b"half a database")
    database.prepare()
    assert database._revision(paths.DATABASE) == database.head() and names(data) == ["musai.db"]


def test_the_migrations_build_the_same_tables_as_the_models():
    command.upgrade(database._alembic(paths.DATABASE), "head")
    migrated = shape(paths.DATABASE)
    paths.DATABASE.unlink()
    database.prepare()
    assert migrated == shape(paths.DATABASE)


@pytest.mark.parametrize("released", RELEASED)
def test_data_from_a_released_version_updates_with_a_copy_first(released):
    command.upgrade(database._alembic(paths.DATABASE), released)
    put(paths.DATABASE)
    database.prepare()
    assert database._revision(paths.DATABASE) == database.head() and read(paths.DATABASE) == ["Ana Núñez"]
    assert f"before-update-{released}.db" in names(paths.DATABASE_COPIES)


def test_a_failed_update_puts_the_data_back(monkeypatch):
    released = RELEASED[0]
    command.upgrade(database._alembic(paths.DATABASE), released)
    put(paths.DATABASE)

    def breaks(config, revision):
        with closing(sqlite3.connect(paths.DATABASE)) as connection, connection:
            connection.execute("DROP TABLE usage_grant")
        raise RuntimeError("a migration bug")

    monkeypatch.setattr(command, "upgrade", breaks)
    with pytest.raises(database.DatabaseProblem, match="Nothing was lost"):
        database.prepare()
    assert read(paths.DATABASE) == ["Ana Núñez"] and database._revision(paths.DATABASE) == released


def test_newer_and_damaged_data_are_refused_and_left_alone(data):
    database.prepare()
    with closing(sqlite3.connect(paths.DATABASE)) as connection, connection:
        connection.execute("UPDATE alembic_version SET version_num = 'ffffffffffff'")
    with pytest.raises(database.DatabaseTooNew, match="newer version"):
        database.prepare()
    paths.DATABASE.write_bytes(b"this is not a database" * 400)
    with pytest.raises(database.DatabaseDamaged, match="daily copies"):
        database.prepare()
    assert paths.DATABASE.read_bytes().startswith(b"this is not") and names(data) == ["musai.db"]


def test_one_copy_a_day_the_last_seven_kept_even_while_the_app_writes():
    database.prepare()
    with closing(sqlite3.connect(paths.DATABASE)) as writing:
        writing.execute("PRAGMA journal_mode=WAL")
        put(paths.DATABASE)  # still in the write-ahead file
        first = date(2026, 12, 21)
        made = [database.daily_copy(first + timedelta(days=day)) for day in range(9)]
        assert all(made) and database.daily_copy(first + timedelta(days=8)) is None
    assert names(paths.DATABASE_COPIES) == [f"musai-{first + timedelta(days=day)}.db" for day in range(2, 9)]
    assert read(made[-1]) == ["Ana Núñez"]
