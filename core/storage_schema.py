"""Stored schema versions for the SQLite state database.

The schema version is a line of its own, not the package version:

* ``1.0.0``: before ``runrecord.skipped_json`` existed
* ``1.1.0``: adds ``runrecord.skipped_json`` (nullable text, JSON list)
* ``1.2.0``: adds ``invocationrecord.attempt_index`` and ``runrecord`` repeat/pass@k columns
* ``1.3.0``: adds ``invocationrecord.transcript_artifact_id``, ``evaluatorresultrecord.turn_index``, and ``toolcallrecord.turn_index``
* ``1.4.0``: adds ``runrecord.preflight_json`` (nullable text, JSON object)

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
V1_1_0 = "1.1.0"
V1_2_0 = "1.2.0"
V1_3_0 = "1.3.0"
SCHEMA_VERSION = "1.4.0"
RUNS_TABLE = "runrecord"
INVOCATIONS_TABLE = "invocationrecord"
EVALUATOR_RESULTS_TABLE = "evaluatorresultrecord"
TOOL_CALLS_TABLE = "toolcallrecord"
SKIPPED_COLUMN = "skipped_json"
PREFLIGHT_COLUMN = "preflight_json"
ATTEMPT_INDEX_COLUMN = "attempt_index"
TRANSCRIPT_ARTIFACT_COLUMN = "transcript_artifact_id"
TURN_INDEX_COLUMN = "turn_index"
RUN_REPEAT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("repeat", "INTEGER DEFAULT 1"),
    ("k", "INTEGER DEFAULT 1"),
    ("pass_at_1", "REAL"),
    ("pass_at_k", "REAL"),
    ("pass_pow_k", "REAL"),
)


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


def _table_columns(db_path: Path, table: str) -> set[str]:
    with closing(sqlite3.connect(db_path)) as c:
        return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}


def _columns(db_path: Path) -> set[str]:
    return _table_columns(db_path, RUNS_TABLE)


def _baseline(db_path: Path):
    def baseline(_schema: str) -> str:
        run_cols = _table_columns(db_path, RUNS_TABLE)
        if not run_cols:
            return ""
        if SKIPPED_COLUMN not in run_cols:
            return BASE_VERSION
        inv_cols = _table_columns(db_path, INVOCATIONS_TABLE)
        has_run_repeat = all(col in run_cols for col, _ in RUN_REPEAT_COLUMNS)
        has_attempt_idx = (not inv_cols) or (ATTEMPT_INDEX_COLUMN in inv_cols)
        if not (has_run_repeat and has_attempt_idx):
            return V1_1_0
        er_cols = _table_columns(db_path, EVALUATOR_RESULTS_TABLE)
        tc_cols = _table_columns(db_path, TOOL_CALLS_TABLE)
        has_transcript = (not inv_cols) or (TRANSCRIPT_ARTIFACT_COLUMN in inv_cols)
        has_er_turn = (not er_cols) or (TURN_INDEX_COLUMN in er_cols)
        has_tc_turn = (not tc_cols) or (TURN_INDEX_COLUMN in tc_cols)
        if not (has_transcript and has_er_turn and has_tc_turn):
            return V1_2_0
        if PREFLIGHT_COLUMN not in run_cols:
            return V1_3_0
        return SCHEMA_VERSION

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


def _add_repeat_columns(db_path: Path) -> None:
    """1.1.0 -> 1.2.0, in one transaction; safe to run twice."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            inv_cols = {
                r[1] for r in conn.execute(f"PRAGMA table_info({INVOCATIONS_TABLE})")
            }
            if inv_cols and ATTEMPT_INDEX_COLUMN not in inv_cols:
                conn.execute(
                    f"ALTER TABLE {INVOCATIONS_TABLE} "
                    f"ADD COLUMN {ATTEMPT_INDEX_COLUMN} INTEGER DEFAULT 0"
                )
            run_cols = {
                r[1] for r in conn.execute(f"PRAGMA table_info({RUNS_TABLE})")
            }
            for col, col_type in RUN_REPEAT_COLUMNS:
                if col not in run_cols:
                    conn.execute(f"ALTER TABLE {RUNS_TABLE} ADD COLUMN {col} {col_type}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _verify_repeat_columns(db_path: Path) -> None:
    inv_cols = _table_columns(db_path, INVOCATIONS_TABLE)
    if inv_cols and ATTEMPT_INDEX_COLUMN not in inv_cols:
        raise RuntimeError(
            f"{INVOCATIONS_TABLE}.{ATTEMPT_INDEX_COLUMN} missing after migration"
        )
    run_cols = _table_columns(db_path, RUNS_TABLE)
    for col, _ in RUN_REPEAT_COLUMNS:
        if col not in run_cols:
            raise RuntimeError(f"{RUNS_TABLE}.{col} missing after migration")


def _add_conversation_columns(db_path: Path) -> None:
    """1.2.0 -> 1.3.0, in one transaction; safe to run twice."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            inv_cols = {
                r[1] for r in conn.execute(f"PRAGMA table_info({INVOCATIONS_TABLE})")
            }
            if inv_cols and TRANSCRIPT_ARTIFACT_COLUMN not in inv_cols:
                conn.execute(
                    f"ALTER TABLE {INVOCATIONS_TABLE} "
                    f"ADD COLUMN {TRANSCRIPT_ARTIFACT_COLUMN} TEXT"
                )
            er_cols = {
                r[1]
                for r in conn.execute(f"PRAGMA table_info({EVALUATOR_RESULTS_TABLE})")
            }
            if er_cols and TURN_INDEX_COLUMN not in er_cols:
                conn.execute(
                    f"ALTER TABLE {EVALUATOR_RESULTS_TABLE} "
                    f"ADD COLUMN {TURN_INDEX_COLUMN} INTEGER"
                )
            tc_cols = {
                r[1] for r in conn.execute(f"PRAGMA table_info({TOOL_CALLS_TABLE})")
            }
            if tc_cols and TURN_INDEX_COLUMN not in tc_cols:
                conn.execute(
                    f"ALTER TABLE {TOOL_CALLS_TABLE} "
                    f"ADD COLUMN {TURN_INDEX_COLUMN} INTEGER"
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _verify_conversation_columns(db_path: Path) -> None:
    inv_cols = _table_columns(db_path, INVOCATIONS_TABLE)
    if inv_cols and TRANSCRIPT_ARTIFACT_COLUMN not in inv_cols:
        raise RuntimeError(
            f"{INVOCATIONS_TABLE}.{TRANSCRIPT_ARTIFACT_COLUMN} missing after migration"
        )
    er_cols = _table_columns(db_path, EVALUATOR_RESULTS_TABLE)
    if er_cols and TURN_INDEX_COLUMN not in er_cols:
        raise RuntimeError(
            f"{EVALUATOR_RESULTS_TABLE}.{TURN_INDEX_COLUMN} missing after migration"
        )
    tc_cols = _table_columns(db_path, TOOL_CALLS_TABLE)
    if tc_cols and TURN_INDEX_COLUMN not in tc_cols:
        raise RuntimeError(
            f"{TOOL_CALLS_TABLE}.{TURN_INDEX_COLUMN} missing after migration"
        )


def _add_preflight_column(db_path: Path) -> None:
    """1.3.0 -> 1.4.0, in one transaction; safe to run twice."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({RUNS_TABLE})")}
            if PREFLIGHT_COLUMN not in cols:
                conn.execute(
                    f"ALTER TABLE {RUNS_TABLE} ADD COLUMN {PREFLIGHT_COLUMN} TEXT"
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _verify_preflight_column(db_path: Path) -> None:
    if PREFLIGHT_COLUMN not in _columns(db_path):
        raise RuntimeError(f"{RUNS_TABLE}.{PREFLIGHT_COLUMN} missing after migration")


def _registry(db_path: Path) -> Registry:
    reg = Registry()
    reg.register(
        Migration(
            V1_1_0,
            SCHEMA,
            up=lambda: _add_skipped_column(db_path),
            verify=lambda: _verify_skipped_column(db_path),
        )
    )
    reg.register(
        Migration(
            V1_2_0,
            SCHEMA,
            up=lambda: _add_repeat_columns(db_path),
            verify=lambda: _verify_repeat_columns(db_path),
        )
    )
    reg.register(
        Migration(
            V1_3_0,
            SCHEMA,
            up=lambda: _add_conversation_columns(db_path),
            verify=lambda: _verify_conversation_columns(db_path),
        )
    )
    reg.register(
        Migration(
            SCHEMA_VERSION,
            SCHEMA,
            up=lambda: _add_preflight_column(db_path),
            verify=lambda: _verify_preflight_column(db_path),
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
