"""core.retention.prune_store: age-based deletion with children, nothing implicit."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from core.retention import TABLES, prune_store
from core.storage import (
    AnnotationRecord, ArtifactRecord, CaseResultRecord, ContractVersionRecord,
    EvaluatorResultRecord, InvocationRecord, RunRecord, SqliteStorage,
    ToolCallRecord, UsageRecordRecord,
)

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=100)
NEW = NOW - timedelta(days=5)


@pytest.fixture
def st(tmp_path):
    return SqliteStorage(f"sqlite:///{tmp_path}/prune.db")


def _art(s, aid, when):
    s.add(ArtifactRecord(
        artifact_id=aid, kind="request", content_type="text/plain",
        storage_backend="inline", text_content="x", created_at=when,
    ))


def _inv(s, name, when, run_id=None):
    for suffix in ("req", "resp", "reason", "args", "res"):
        _art(s, f"{name}-{suffix}", when)
    s.add(InvocationRecord(
        invocation_id=name, run_id=run_id, source="offline_run", target="t",
        started_at=when, status="pass",
        request_artifact_id=f"{name}-req", response_artifact_id=f"{name}-resp",
        metadata_json=json.dumps({"reasoning_artifact_id": f"{name}-reason"}),
    ))
    s.flush()
    s.add(EvaluatorResultRecord(
        evaluator_result_id=f"{name}-er", invocation_id=name, evaluator="e"))
    s.add(ToolCallRecord(
        tool_call_id=f"{name}-tc", invocation_id=name, step_index=0,
        tool_name="t", args_artifact_id=f"{name}-args",
        result_artifact_id=f"{name}-res", started_at=when, status="success"))
    s.add(UsageRecordRecord(
        usage_id=f"{name}-u", invocation_id=name, scope="agent", model="m"))
    s.add(AnnotationRecord(
        annotation_id=f"{name}-an", invocation_id=name, reviewer="r",
        created_at=when))


def _run(s, rid, when):
    s.add(RunRecord(
        run_id=rid, dataset="d", target="t", started_at=when, duration_ms=1,
        passed=True, results_json="[]"))


@pytest.fixture
def seeded(st):
    with Session(st.engine) as s:
        _run(s, "run-old", OLD)
        _run(s, "run-new", NEW)
        _run(s, "run-straddle", OLD)  # old start, but one invocation survives
        _inv(s, "old1", OLD, "run-old")
        _inv(s, "old2", OLD)  # gateway traffic: no run
        _inv(s, "new1", NEW, "run-new")
        _inv(s, "new2", NEW, "run-straddle")
        _art(s, "contract-art", OLD)
        s.add(ContractVersionRecord(
            contract_version_id="cv", contract_name="c", contract_hash="h",
            artifact_id="contract-art", created_at=OLD))
        s.add(CaseResultRecord(
            dataset="d", target_id="t", case_id="c1", case_hash="h", passed=True,
            evaluators_json="[]", run_id="run-old", at=OLD.isoformat()))
        s.commit()
    return st


def _ids(st, model, col):
    with Session(st.engine) as s:
        return {getattr(r, col) for r in s.exec(select(model)).all()}


def _snapshot(st):
    return (
        _ids(st, InvocationRecord, "invocation_id"),
        _ids(st, ArtifactRecord, "artifact_id"),
        _ids(st, RunRecord, "run_id"),
    )


def test_dry_run_counts_per_table_and_deletes_nothing(seeded):
    before = _snapshot(seeded)
    res = prune_store(seeded, 30, dry_run=True, now=NOW)
    assert res["dry_run"] is True
    assert set(res["counts"]) == set(TABLES)
    assert res["counts"] == {
        "invocations": 2, "evaluator_results": 2, "tool_calls": 2,
        "usage_records": 2, "annotations": 2, "artifacts": 10, "runs": 1,
    }
    assert _snapshot(seeded) == before


def test_prune_deletes_old_rows_with_children_and_keeps_the_rest(seeded):
    res = prune_store(seeded, 30, now=NOW)
    invs, arts, runs = _snapshot(seeded)
    assert invs == {"new1", "new2"}
    assert runs == {"run-new", "run-straddle"}
    assert arts == {f"{n}-{k}" for n in ("new1", "new2")
                    for k in ("req", "resp", "reason", "args", "res")} | {"contract-art"}
    for model, col, keep in (
        (EvaluatorResultRecord, "invocation_id", {"new1", "new2"}),
        (ToolCallRecord, "invocation_id", {"new1", "new2"}),
        (UsageRecordRecord, "invocation_id", {"new1", "new2"}),
        (AnnotationRecord, "invocation_id", {"new1", "new2"}),
    ):
        assert _ids(seeded, model, col) == keep
    assert res["counts"]["invocations"] == 2


def test_case_results_are_never_pruned(seeded):
    prune_store(seeded, 30, now=NOW)
    assert _ids(seeded, CaseResultRecord, "case_id") == {"c1"}


def test_prune_is_idempotent(seeded):
    prune_store(seeded, 30, now=NOW)
    again = prune_store(seeded, 30, now=NOW)
    assert set(again["counts"].values()) == {0}


def test_shared_artifact_survives_while_a_new_row_references_it(seeded):
    with Session(seeded.engine) as s:
        inv = s.get(InvocationRecord, "new1")
        inv.request_artifact_id = "old1-req"
        s.add(inv)
        s.commit()
    prune_store(seeded, 30, now=NOW)
    assert "old1-req" in _ids(seeded, ArtifactRecord, "artifact_id")


def test_ttl_boundary_uses_started_at(seeded):
    # 100-day-old rows survive a 101-day TTL, go with a 99-day one.
    assert prune_store(seeded, 101, dry_run=True, now=NOW)["counts"]["invocations"] == 0
    assert prune_store(seeded, 99, dry_run=True, now=NOW)["counts"]["invocations"] == 2


def test_nonpositive_ttl_is_rejected(seeded):
    with pytest.raises(ValueError):
        prune_store(seeded, 0)


def test_nothing_is_deleted_at_startup_or_by_writes(tmp_path):
    st = SqliteStorage(f"sqlite:///{tmp_path}/p.db")
    with Session(st.engine) as s:
        _inv(s, "old1", OLD)
        s.commit()
    reopened = SqliteStorage(f"sqlite:///{tmp_path}/p.db")
    assert _ids(reopened, InvocationRecord, "invocation_id") == {"old1"}
