"""Run.skipped persists in SqliteStorage; older databases are migrated."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core import storage_schema
from core.models import Run
from core.storage import SqliteStorage
from core.storage_schema import SCHEMA_VERSION, StorageMigrationError

OLD_DDL = """
CREATE TABLE runrecord (
    run_id VARCHAR NOT NULL,
    dataset VARCHAR NOT NULL,
    target VARCHAR NOT NULL,
    started_at DATETIME NOT NULL,
    duration_ms INTEGER NOT NULL,
    passed BOOLEAN NOT NULL,
    results_json VARCHAR NOT NULL,
    PRIMARY KEY (run_id)
)
"""


def _run(run_id: str = "new", skipped: list[str] | None = None) -> Run:
    return Run(
        run_id=run_id,
        dataset="ds",
        target="tg",
        results=[],
        started_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        duration_ms=7,
        passed=True,
        skipped=skipped if skipped is not None else [],
    )


def _old_db(path: Path, rows: int = 2) -> None:
    with closing(sqlite3.connect(path)) as c, c:
        c.execute(OLD_DDL)
        for i in range(rows):
            c.execute(
                "INSERT INTO runrecord VALUES (?,?,?,?,?,?,?)",
                (f"old{i}", "ds", "tg", "2025-01-01 00:00:00.000000", 5, 1,
                 json.dumps([])),
            )


def _columns(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as c:
        return {r[1] for r in c.execute("PRAGMA table_info(runrecord)")}


def _url(path: Path) -> str:
    return f"sqlite:///{path}"


def _version_file(path: Path) -> Path:
    return storage_schema.schema_dir(path) / storage_schema.SCHEMA / "version"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / ".eva" / "state.db"


def test_round_trip_skipped_fresh_db(db: Path) -> None:
    s = SqliteStorage(_url(db))
    s.save_run(_run(skipped=["a", "b"]))
    assert s.get_run("new").skipped == ["a", "b"]
    assert s.list_runs()[0].skipped == ["a", "b"]


def test_round_trip_skipped_survives_reopen(db: Path) -> None:
    SqliteStorage(_url(db)).save_run(_run(skipped=["x"]))
    assert SqliteStorage(_url(db)).get_run("new").skipped == ["x"]


@pytest.mark.asyncio
async def test_get_runs_returns_skipped(db: Path) -> None:
    s = SqliteStorage(_url(db))
    s.save_run(_run(skipped=["x"]))
    assert (await s.get_runs("ds", "tg"))[0].skipped == ["x"]


def test_fresh_db_runs_no_migration_and_is_stamped(db: Path, monkeypatch) -> None:
    calls: list[str] = []
    real = storage_schema._add_skipped_column
    monkeypatch.setattr(
        storage_schema, "_add_skipped_column",
        lambda p: (calls.append("up"), real(p))[1],
    )
    SqliteStorage(_url(db))
    assert calls == []
    assert _version_file(db).read_text() == SCHEMA_VERSION


def test_old_db_gains_column_and_keeps_rows(db: Path) -> None:
    db.parent.mkdir(parents=True)
    _old_db(db)
    assert "skipped_json" not in _columns(db)
    s = SqliteStorage(_url(db))
    assert "skipped_json" in _columns(db)
    assert sorted(r.run_id for r in s.list_runs()) == ["old0", "old1"]
    assert all(r.skipped == [] for r in s.list_runs())
    s.save_run(_run(skipped=["q"]))
    assert s.get_run("new").skipped == ["q"]
    assert s.get_run("old0").skipped == []
    assert _version_file(db).read_text() == SCHEMA_VERSION


def test_old_db_is_backed_up_before_migration(db: Path) -> None:
    db.parent.mkdir(parents=True)
    _old_db(db)
    SqliteStorage(_url(db))
    backups = list((storage_schema.schema_dir(db) / "backups").rglob("state.db"))
    assert len(backups) == 1
    assert "skipped_json" not in _columns(backups[0])


def test_second_open_is_noop(db: Path, monkeypatch) -> None:
    db.parent.mkdir(parents=True)
    _old_db(db)
    SqliteStorage(_url(db))
    calls: list[str] = []
    monkeypatch.setattr(
        storage_schema, "_add_skipped_column", lambda p: calls.append("up")
    )
    SqliteStorage(_url(db)).save_run(_run(skipped=["z"]))
    assert calls == []
    assert SqliteStorage(_url(db)).get_run("new").skipped == ["z"]


def test_in_memory_store_works_and_touches_no_files(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for url in ("sqlite://", "sqlite:///:memory:"):
        s = SqliteStorage(url)
        s.save_run(_run(skipped=["m"]))
        assert s.get_run("new").skipped == ["m"]
    assert list(tmp_path.iterdir()) == []


def test_failing_migration_raises_and_restores_old_data(
    db: Path, monkeypatch
) -> None:
    db.parent.mkdir(parents=True)
    _old_db(db)

    def boom(path):
        raise RuntimeError("boom")

    monkeypatch.setattr(storage_schema, "_verify_skipped_column", boom)
    with pytest.raises(StorageMigrationError) as ei:
        SqliteStorage(_url(db))
    msg = str(ei.value)
    assert str(db) in msg and "1.1.0" in msg and "boom" in msg
    # file restored from the backup: old shape, rows readable
    assert "skipped_json" not in _columns(db)
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT count(*) FROM runrecord").fetchone()[0] == 2
    assert _version_file(db).read_text() == "1.0.0"
    # a later open with a healthy migration succeeds
    monkeypatch.undo()
    s = SqliteStorage(_url(db))
    assert "skipped_json" in _columns(db)
    assert len(s.list_runs()) == 2


def test_failing_up_does_not_leave_half_migrated_store(
    db: Path, monkeypatch
) -> None:
    db.parent.mkdir(parents=True)
    _old_db(db)
    real_add = storage_schema._execute_add_column

    def alter_then_fail(conn):
        real_add(conn)
        raise RuntimeError("late failure")

    monkeypatch.setattr(storage_schema, "_execute_add_column", alter_then_fail)
    with pytest.raises(StorageMigrationError):
        SqliteStorage(_url(db))
    assert "skipped_json" not in _columns(db)
    assert _version_file(db).read_text() == "1.0.0"


def test_failing_up_restores_backup_over_committed_damage(
    db: Path, monkeypatch
) -> None:
    """An up that changed the file and then failed is undone from the backup."""
    db.parent.mkdir(parents=True)
    _old_db(db)

    def damage_then_fail(path):
        with closing(sqlite3.connect(path)) as c, c:
            c.execute("DELETE FROM runrecord")
        raise RuntimeError("up failed")

    monkeypatch.setattr(storage_schema, "_add_skipped_column", damage_then_fail)
    with pytest.raises(StorageMigrationError) as ei:
        SqliteStorage(_url(db))
    assert "up failed" in str(ei.value)
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT count(*) FROM runrecord").fetchone()[0] == 2
    assert "skipped_json" not in _columns(db)
    assert _version_file(db).read_text() == "1.0.0"
    monkeypatch.undo()
    assert len(SqliteStorage(_url(db)).list_runs()) == 2


def test_version_files_are_per_database(tmp_path: Path) -> None:
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    _old_db(a)
    SqliteStorage(_url(b))
    SqliteStorage(_url(a))
    assert "skipped_json" in _columns(a)
    assert "skipped_json" in _columns(b)
