"""Stored schema versions for the SQLite state database.

The schema version is a line of its own, not the package version:

* ``1.0.0``: before ``runrecord.skipped_json`` existed
* ``1.1.0``: adds ``runrecord.skipped_json`` (nullable text, JSON list)

``SqliteStorage`` calls :func:`migrate_sqlite` right after ``create_all`` on
every open. The version is recorded by hop-top-kit's migrator in
``<db file>.schema/state/version``, beside the database it describes, so two
database files never share a version. Backups of the pre-migration file go
to ``<db file>.schema/backups/state/``; the migrator's lock file is
``<db file>.schema/state/.lock``.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from hop_top_kit.upgrade import Migration, Migrator, Registry
from hop_top_kit.upgrade.drivers import SqliteDriver
from sqlalchemy import Engine
from sqlalchemy.engine import make_url

TOOL = "eva"
SCHEMA = "state"  # driver name; also Migration.schema
BASE_VERSION = "1.0.0"
SCHEMA_VERSION = "1.1.0"
RUNS_TABLE = "runrecord"
SKIPPED_COLUMN = "skipped_json"


class StorageMigrationError(RuntimeError):
    """The stored schema could not be brought to the current version."""


def schema_dir(db_path: Path) -> Path:
    """Where version file, lock and backups of *db_path* live."""
    return db_path.with_name(db_path.name + ".schema")


def sqlite_file(db_url: str) -> Path | None:
    """The database file named by *db_url*; ``None`` for an in-memory one
    (no database part, ``:memory:``, or ``mode=memory``)."""
    url = make_url(db_url)
    name = url.database
    if not name or name == ":memory:" or name.startswith("file::memory:"):
        return None
    if url.query.get("mode") == "memory":
        return None
    return Path(name)


def _columns(db_path: Path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as c:
        return {r[1] for r in c.execute(f"PRAGMA table_info({RUNS_TABLE})")}


def _baseline(db_path: Path):
    def baseline(_schema: str) -> str:
        cols = _columns(db_path)
        if not cols:
            return ""
        return SCHEMA_VERSION if SKIPPED_COLUMN in cols else BASE_VERSION

    return baseline


def _execute_add_column(conn: sqlite3.Connection) -> None:
    conn.execute(f"ALTER TABLE {RUNS_TABLE} ADD COLUMN {SKIPPED_COLUMN} TEXT")


def _add_skipped_column(db_path: Path) -> None:
    """1.0.0 -> 1.1.0, in one transaction; safe to run twice."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({RUNS_TABLE})")}
            if SKIPPED_COLUMN not in cols:
                _execute_add_column(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _verify_skipped_column(db_path: Path) -> None:
    if SKIPPED_COLUMN not in _columns(db_path):
        raise RuntimeError(f"{RUNS_TABLE}.{SKIPPED_COLUMN} missing after migration")


def _registry(db_path: Path) -> Registry:
    reg = Registry()
    reg.register(
        Migration(
            SCHEMA_VERSION,
            SCHEMA,
            up=lambda: _add_skipped_column(db_path),
            verify=lambda: _verify_skipped_column(db_path),
        )
    )
    return reg


def migrate_sqlite(engine: Engine, db_url: str) -> None:
    """Bring the database behind *engine* to :data:`SCHEMA_VERSION`.

    Call after ``create_all``. In-memory databases have no file and are
    skipped. Pooled connections are closed before and after: a restore swaps
    the file, and a connection opened on the old one would keep reading it.
    Raises :class:`StorageMigrationError` naming the database and the step.
    """
    db_path = sqlite_file(db_url)
    if db_path is None:
        return
    data_dir = schema_dir(db_path)
    migrator = Migrator(
        TOOL,
        SCHEMA_VERSION,
        data_dir=data_dir,
        registry=_registry(db_path),
        baseline=_baseline(db_path),
    )
    migrator.add_driver(SqliteDriver(db_path, name=SCHEMA, tool=TOOL, data_dir=data_dir))
    engine.dispose()
    try:
        migrator.run(threading.Event())
    except Exception as e:
        raise StorageMigrationError(
            f"cannot migrate state database {db_path} to schema {SCHEMA_VERSION}: {e}"
            f" (backups and version: {data_dir})"
        ) from e
    finally:
        engine.dispose()
