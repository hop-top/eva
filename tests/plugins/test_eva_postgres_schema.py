"""eva-postgres persists Run.skipped and migrates older databases.

Needs a real PostgreSQL: pass --integration and set EVA_TEST_POSTGRES_URL
(an empty database is enough; tables eva_runs and eva_schema_versions are
dropped and recreated).
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.integration

URL = os.environ.get("EVA_TEST_POSTGRES_URL")

if not URL:
    pytest.skip("EVA_TEST_POSTGRES_URL not set", allow_module_level=True)

from core.models import Run  # noqa: E402
from core.storage_schema import StorageMigrationError  # noqa: E402
from eva_postgres import schema  # noqa: E402
from eva_postgres.adapter import PostgresStorageAdapter  # noqa: E402

OLD_DDL = """
CREATE TABLE eva_runs (
    run_id VARCHAR NOT NULL,
    dataset VARCHAR NOT NULL,
    target VARCHAR NOT NULL,
    started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    duration_ms INTEGER NOT NULL,
    passed BOOLEAN NOT NULL,
    results_json TEXT,
    PRIMARY KEY (run_id)
)
"""


def _run(run_id: str = "new", skipped: list[str] | None = None) -> Run:
    return Run(
        run_id=run_id, dataset="ds", target="tg", results=[],
        started_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        duration_ms=7, passed=True, skipped=skipped or [],
    )


@pytest.fixture
def admin():
    eng = create_engine(URL.replace("postgresql://", "postgresql+psycopg2://", 1))
    def reset():
        with eng.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS eva_runs"))
            c.execute(text("DROP TABLE IF EXISTS eva_schema_versions"))
    reset()
    yield eng
    reset()
    eng.dispose()


@pytest.fixture
def old_db(admin):
    with admin.begin() as c:
        c.execute(text(OLD_DDL))
        for i in range(2):
            c.execute(text(
                "INSERT INTO eva_runs VALUES (:r,'ds','tg','2025-01-01',5,true,'[]')"
            ), {"r": f"old{i}"})
    return admin


def _columns(eng) -> set[str]:
    with eng.connect() as c:
        rows = c.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='eva_runs'"))
        return {r[0] for r in rows}


def _stored_version(eng) -> str:
    with eng.connect() as c:
        rows = c.execute(text("SELECT * FROM eva_schema_versions")).fetchall()
    assert len(rows) == 1
    return next(v for v in rows[0] if isinstance(v, str) and v[0].isdigit())


def _open() -> PostgresStorageAdapter:
    a = PostgresStorageAdapter(url=URL)
    a.setup()
    return a


def test_fresh_round_trip_and_no_migration(admin, monkeypatch):
    ups: list[int] = []
    real = schema._add_skipped_column
    monkeypatch.setattr(schema, "_add_skipped_column",
                        lambda e: (ups.append(1), real(e))[1])
    a = _open()
    assert ups == []
    assert _stored_version(admin) == schema.SCHEMA_VERSION
    a.save_run(_run(skipped=["a", "b"]))
    assert a.get_run("new").skipped == ["a", "b"]
    assert a.list_runs()[0].skipped == ["a", "b"]


def test_old_schema_is_migrated_and_old_rows_load_empty(old_db):
    assert "skipped_json" not in _columns(old_db)
    a = _open()
    assert "skipped_json" in _columns(old_db)
    assert _stored_version(old_db) == schema.SCHEMA_VERSION
    assert {r.run_id for r in a.list_runs()} == {"old0", "old1"}
    assert all(r.skipped == [] for r in a.list_runs())
    a.save_run(_run(skipped=["q"]))
    assert a.get_run("new").skipped == ["q"]
    assert a.get_run("old0").skipped == []


def test_second_open_is_noop(old_db, monkeypatch):
    _open()
    ups: list[int] = []
    monkeypatch.setattr(schema, "_add_skipped_column", lambda e: ups.append(1))
    _open()
    assert ups == []


def test_concurrent_stores_apply_migration_once(old_db, monkeypatch):
    ups: list[int] = []
    real = schema._add_skipped_column
    monkeypatch.setattr(schema, "_add_skipped_column",
                        lambda e: (ups.append(1), real(e))[1])
    errors: list[BaseException] = []

    def go():
        try:
            _open()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert len(ups) == 1
    assert "skipped_json" in _columns(old_db)


def test_failed_migration_raises_and_leaves_old_schema(old_db, monkeypatch):
    real = schema._execute_add_column

    def alter_then_fail(conn):
        real(conn)
        raise RuntimeError("late failure")

    monkeypatch.setattr(schema, "_execute_add_column", alter_then_fail)
    with pytest.raises(StorageMigrationError) as ei:
        _open()
    msg = str(ei.value)
    assert "late failure" in msg and "1.1.0" in msg
    assert "skipped_json" not in _columns(old_db)  # DDL rolled back
    assert _stored_version(old_db) == schema.BASE_VERSION
    monkeypatch.undo()
    a = _open()  # retry succeeds
    assert "skipped_json" in _columns(old_db)
    assert len(a.list_runs()) == 2


def test_error_names_database(old_db, monkeypatch):
    def boom(engine):
        raise RuntimeError("boom")

    monkeypatch.setattr(schema, "_add_skipped_column", boom)
    with pytest.raises(StorageMigrationError) as ei:
        _open()
    host = old_db.url.host
    assert host in str(ei.value) and old_db.url.database in str(ei.value)
    if old_db.url.password:
        assert f":{old_db.url.password}@" not in str(ei.value)


def test_pool_of_one_connection_is_refused_clearly(old_db):
    eng = create_engine(URL.replace("postgresql://", "postgresql+psycopg2://", 1),
                        pool_size=1, max_overflow=0, pool_timeout=2)
    with pytest.raises(StorageMigrationError) as ei:
        schema.migrate_postgres(eng)
    assert "two connections" in str(ei.value)
    assert "skipped_json" not in _columns(old_db)
