"""The desktop app's own database (`musai/desktop/database.py`)."""

import sqlite3
from contextlib import closing
from datetime import date, timedelta
from functools import partial

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine
from sqlmodel import SQLModel

import musai.models  # noqa: F401
from musai import paths
from musai.desktop import database

#: The migration each released desktop version shipped with. Add one line per release: the test
#: below then proves that version's data still updates. The first, from December 13, 2026, stands in
#: as an older database; beta.1 to beta.6 shipped with the second, beta.7 with the third, beta.8 and
#: beta.9 with the fourth.
RELEASED = ("a3b4c5d6e7f8", "d6e7f8a9b0c1", "e7f8a9b0c1d2", "f8a9b0c1d2e3", "a9b0c1d2e3f4", "b1c2d3e4f5a7")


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


def rules(file):
    """What each table refuses twice, and the other columns it can search fast."""
    engine = create_engine(database._url(file))
    try:
        look = inspect(engine)
        unique, searched = set(), set()
        for table in look.get_table_names():
            unique |= {(table, *rule["column_names"]) for rule in look.get_unique_constraints(table)}
            for index in look.get_indexes(table):
                (unique if index["unique"] else searched).add((table, *index["column_names"]))
        return unique, searched - unique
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
    migrated = shape(paths.DATABASE), rules(paths.DATABASE)
    paths.DATABASE.unlink()
    database.prepare()
    assert migrated == (shape(paths.DATABASE), rules(paths.DATABASE))


def test_a_computer_set_up_before_the_rules_existed_gets_them_and_keeps_its_data():
    database.prepare()
    complete = rules(paths.DATABASE)
    with closing(sqlite3.connect(paths.DATABASE)) as connection, connection:
        for index in ("ix_ai_usage_actor_day", "ix_professor_credential_unique", "ix_audit_log_created_at"):
            connection.execute(f"DROP INDEX {index}")
        connection.execute("UPDATE alembic_version SET version_num = 'd6e7f8a9b0c1'")
        connection.executemany("INSERT INTO ai_usage (actor, day, requests, tokens_in, tokens_out, errors, blocked, updated_at) "
                               "VALUES (?, ?, ?, 0, 0, 0, 0, '2026-12-22')",
                               [("ana", "2026-12-22", 5), ("ana", "2026-12-22", 1), ("ana", "2026-12-21", 2)])
        connection.execute("INSERT INTO professor (id, email, full_name, is_admin, is_coordinator, access, created_at, last_seen_at) "
                           "VALUES (1, 'ana@uach.mx', 'Ana', 0, 0, '', '2026-12-22', '2026-12-22')")
        connection.executemany("INSERT INTO professor_credential (professor_id, system, username, secret_enc, updated_at) "
                               "VALUES (1, ?, 'ana', ?, '2026-12-22')",
                               [("moodle", "old"), ("moodle", "new"), ("sega", "other")])
    database.prepare()
    assert rules(paths.DATABASE) == complete
    with closing(sqlite3.connect(paths.DATABASE)) as connection:
        assert connection.execute("SELECT day, requests FROM ai_usage ORDER BY day").fetchall() == [
            ("2026-12-21", 2), ("2026-12-22", 5)]
        assert connection.execute("SELECT system, secret_enc FROM professor_credential ORDER BY system").fetchall() == [
            ("moodle", "new"), ("sega", "other")]


@pytest.mark.parametrize("released", RELEASED)
def test_data_from_a_released_version_updates_with_a_copy_first(released):
    command.upgrade(database._alembic(paths.DATABASE), released)
    put(paths.DATABASE)
    database.prepare()
    assert database._revision(paths.DATABASE) == database.head() and read(paths.DATABASE) == ["Ana Núñez"]
    assert (f"before-update-{released}.db" in names(paths.DATABASE_COPIES)) == (released != database.head())


def test_a_failed_update_puts_the_data_back(monkeypatch):
    released = RELEASED[0]
    command.upgrade(database._alembic(paths.DATABASE), released)
    put(paths.DATABASE)

    def breaks(config, revision):
        with closing(sqlite3.connect(config.attributes["url"].removeprefix("sqlite:///"))) as connection, connection:
            connection.execute("DROP TABLE usage_grant")
        raise RuntimeError("a migration bug")

    monkeypatch.setattr(command, "upgrade", breaks)
    with pytest.raises(database.DatabaseProblem, match="Nothing was lost"):
        database.prepare()
    assert read(paths.DATABASE) == ["Ana Núñez"] and database._revision(paths.DATABASE) == released
    assert names(paths.DATABASE.parent) == ["database_copies", "musai.db"]


@pytest.mark.parametrize("statement", [1, 4, 9])
def test_an_update_cut_off_halfway_leaves_the_data_and_the_next_start_finishes(statement):
    """Quit ends the program at once, and a battery ends it too. In a file being changed in place, that left a
    database no start could open again (found in review, December 22, 2026)."""
    command.upgrade(database._alembic(paths.DATABASE), RELEASED[0])
    with closing(sqlite3.connect(paths.DATABASE)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    put(paths.DATABASE)
    seen = []

    class Cut(BaseException):
        """The program ends here."""

    def cut(connection, cursor, sql, *_):
        seen.append(sql)
        if len(seen) == statement:
            raise Cut

    event.listen(Engine, "before_cursor_execute", cut)
    try:
        with pytest.raises(Cut):
            database.prepare()
    finally:
        event.remove(Engine, "before_cursor_execute", cut)
    assert read(paths.DATABASE) == ["Ana Núñez"] and database._revision(paths.DATABASE) == RELEASED[0]
    database.prepare()
    assert read(paths.DATABASE) == ["Ana Núñez"] and database._revision(paths.DATABASE) == database.head()


def test_missing_data_never_becomes_an_empty_app_and_the_newest_copy_can_be_opened(data):
    database.prepare()
    put(paths.DATABASE)
    database.daily_copy()
    (paths.DATABASE_COPIES / "musai-2099-01-01.db").write_bytes(b"cut off")  # newer, and no use
    paths.DATABASE.unlink()
    with pytest.raises(database.DatabaseDamaged, match="missing"):
        database.prepare()
    assert not paths.DATABASE.exists()
    copy, day = database.newest_copy()
    assert copy.name == f"musai-{date.today()}.db" and day == date.today()
    database.rescue(copy)
    database.prepare()
    assert read(paths.DATABASE) == ["Ana Núñez"]


def test_opening_a_copy_keeps_the_damaged_file(data):
    database.prepare()
    put(paths.DATABASE)
    database.daily_copy()
    paths.DATABASE.write_bytes(b"this is not a database" * 400)
    (data / "musai.db-wal").write_bytes(b"left behind")
    database.rescue(database.newest_copy()[0])
    database.prepare()
    assert read(paths.DATABASE) == ["Ana Núñez"]
    assert [name for name in names(data) if name.startswith("musai-damaged-")] and "musai.db-wal" not in names(data)


def test_a_file_another_program_holds_is_busy_not_damaged(monkeypatch):
    database.prepare()
    monkeypatch.setattr(database, "BUSY_WAIT_S", 0)
    monkeypatch.setattr(database.sqlite3, "connect", partial(sqlite3.connect, timeout=0))
    with closing(sqlite3.connect(paths.DATABASE, isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(database.DatabaseBusy, match="Another program"):
            database._revision(paths.DATABASE, wait=0)
    database.prepare()


def test_a_copy_that_fails_never_stops_the_app_from_opening(monkeypatch):
    database.prepare()

    def full(*_):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(database, "_copy", full)
    database.prepare()


def test_newer_and_damaged_data_are_refused_and_left_alone(data):
    database.prepare()
    with closing(sqlite3.connect(paths.DATABASE)) as connection, connection:
        connection.execute("UPDATE alembic_version SET version_num = 'ffffffffffff'")
    with pytest.raises(database.DatabaseTooNew, match="newer version"):
        database.prepare()
    paths.DATABASE.write_bytes(b"this is not a database" * 400)
    with pytest.raises(database.DatabaseDamaged, match="damaged"):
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
