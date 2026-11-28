"""`eva store prune`: dry run, delete, json, exit codes."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import Session, select

from core.storage import InvocationRecord, RunRecord, SqliteStorage

pytestmark = pytest.mark.e2e
REPO = Path(__file__).resolve().parents[2]


def eva(cwd, *args):
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        check=False, capture_output=True, text=True, cwd=cwd, env=env,
    )


@pytest.fixture
def db(tmp_path):
    path = tmp_path / ".eva" / "state.db"
    st = SqliteStorage(f"sqlite:///{path}")
    now = datetime.now(tz=timezone.utc)
    with Session(st.engine) as s:
        for name, age in (("old", 100), ("new", 1)):
            s.add(InvocationRecord(
                invocation_id=name, source="gateway_proxy", target="t",
                started_at=now - timedelta(days=age), status="pass"))
        s.commit()
    return st


def remaining(st):
    with Session(st.engine) as s:
        return {i.invocation_id for i in s.exec(select(InvocationRecord)).all()}


def test_dry_run_reports_and_keeps_data(tmp_path, db):
    r = eva(tmp_path, "store", "prune", "--older-than-days", "30", "--dry-run",
            "--format", "json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["dry_run"] is True and out["older_than_days"] == 30
    assert out["counts"]["invocations"] == 1
    assert set(out["counts"]) == {
        "invocations", "evaluator_results", "tool_calls", "usage_records",
        "annotations", "artifacts", "runs",
    }
    assert remaining(db) == {"old", "new"}


def test_prune_deletes_old_and_is_idempotent(tmp_path, db):
    r = eva(tmp_path, "store", "prune", "--older-than-days", "30")
    assert r.returncode == 0, r.stderr
    assert "Deleted" in r.stdout
    assert remaining(db) == {"new"}
    again = json.loads(eva(tmp_path, "store", "prune", "--older-than-days", "30",
                           "--format", "json").stdout)
    assert again["counts"]["invocations"] == 0


def test_ttl_defaults_to_config(tmp_path, db):
    (tmp_path / "eva.yaml").write_text("observability:\n  retention_ttl_days: 30\n")
    r = eva(tmp_path, "store", "prune", "--format", "json")
    assert json.loads(r.stdout)["older_than_days"] == 30
    assert remaining(db) == {"new"}


def test_no_age_given_exits_2_and_deletes_nothing(tmp_path, db):
    r = eva(tmp_path, "store", "prune")
    assert r.returncode == 2
    assert "retention_ttl_days" in r.stderr
    assert remaining(db) == {"old", "new"}


def test_bad_format_and_zero_days_exit_2(tmp_path, db):
    assert eva(tmp_path, "store", "prune", "--older-than-days", "5",
               "--format", "yaml").returncode == 2
    assert eva(tmp_path, "store", "prune", "--older-than-days", "0").returncode == 2


def test_missing_db_exits_1_without_creating_it(tmp_path):
    r = eva(tmp_path, "store", "prune", "--older-than-days", "5", "--db", "nope.db")
    assert r.returncode == 1
    assert not (tmp_path / "nope.db").exists()


def test_db_flag(tmp_path, db):
    other = tmp_path / "other.db"
    os.replace(tmp_path / ".eva" / "state.db", other)
    r = eva(tmp_path, "store", "prune", "--older-than-days", "30", "--db", str(other))
    assert r.returncode == 0, r.stderr
