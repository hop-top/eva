"""Stored schema versions for the eva-postgres tables.

The schema version is a line of its own, not the package version:

* ``1.0.0``: before ``eva_runs.skipped_json`` existed
* ``1.1.0``: adds ``eva_runs.skipped_json`` (nullable text, JSON list)

``PostgresStorageAdapter.setup`` calls :func:`migrate_postgres` right after
``create_all``. hop-top-kit's migrator records the version as a row in
``eva_schema_versions`` and holds an advisory lock while it runs, so several
processes opening one old database apply a migration once. It needs a
connection pool of at least two; the SQLAlchemy default is five.

eva does not back up PostgreSQL. The migration is one transaction, so a
failure leaves the tables as they were.
"""
from __future__ import annotations

import tempfile
import threading

from core.storage_schema import StorageMigrationError
from hop_top_kit.upgrade import Migration, Migrator, Registry
from hop_top_kit.upgrade.drivers import PostgresDriver
from sqlalchemy import Connection, Engine, inspect, text

TOOL = "eva"
SCHEMA = "eva-postgres"  # driver name; also Migration.schema
VERSION_TABLE = "eva_schema_versions"
BASE_VERSION = "1.0.0"
SCHEMA_VERSION = "1.1.0"
RUNS_TABLE = "eva_runs"
SKIPPED_COLUMN = "skipped_json"


def _columns(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        insp = inspect(conn)
        if not insp.has_table(RUNS_TABLE):
            return set()
        return {c["name"] for c in insp.get_columns(RUNS_TABLE)}


def _baseline(engine: Engine):
    def baseline(_schema: str) -> str:
        cols = _columns(engine)
        if not cols:
            return ""
        return SCHEMA_VERSION if SKIPPED_COLUMN in cols else BASE_VERSION

    return baseline


def _execute_add_column(conn: Connection) -> None:
    conn.execute(
        text(f"ALTER TABLE {RUNS_TABLE} ADD COLUMN IF NOT EXISTS {SKIPPED_COLUMN} TEXT")
    )


def _add_skipped_column(engine: Engine) -> None:
    """1.0.0 -> 1.1.0 in one transaction; safe to run twice."""
    with engine.begin() as conn:
        _execute_add_column(conn)


def _verify_skipped_column(engine: Engine) -> None:
    if SKIPPED_COLUMN not in _columns(engine):
        raise RuntimeError(f"{RUNS_TABLE}.{SKIPPED_COLUMN} missing after migration")


def _registry(engine: Engine) -> Registry:
    reg = Registry()
    reg.register(
        Migration(
            SCHEMA_VERSION,
            SCHEMA,
            up=lambda: _add_skipped_column(engine),
            verify=lambda: _verify_skipped_column(engine),
        )
    )
    return reg


def migrate_postgres(engine: Engine) -> None:
    """Bring the database behind *engine* to :data:`SCHEMA_VERSION`.

    Call after ``create_all``. Raises :class:`StorageMigrationError` naming
    the database and the step; never continues on a failed migration.
    """
    # The migrator keeps backups and a version file under a data dir even
    # when the driver cannot back up; for PostgreSQL none of it is kept.
    with tempfile.TemporaryDirectory(prefix="eva-schema-") as data_dir:
        migrator = Migrator(
            TOOL,
            SCHEMA_VERSION,
            data_dir=data_dir,
            registry=_registry(engine),
            baseline=_baseline(engine),
        )
        migrator.add_driver(PostgresDriver(engine.raw_connection, VERSION_TABLE, name=SCHEMA))
        try:
            migrator.run(threading.Event())
        except Exception as e:
            where = engine.url.render_as_string(hide_password=True)
            raise StorageMigrationError(
                f"cannot migrate PostgreSQL database {where} to schema {SCHEMA_VERSION}: {e}"
                " (eva takes no PostgreSQL backup; the recorded schema version is in"
                f" table {VERSION_TABLE})"
            ) from e
