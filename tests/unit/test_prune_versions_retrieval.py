"""eva store prune with retrieval artifacts and contract version artifacts."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, select

from core.contract import contract_hash, contract_version_id
from core.models import Artifact, Invocation
from core.retention import prune_store
from core.storage import ArtifactRecord, ContractVersionRecord, InvocationRecord, SqliteStorage

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=100)
NEW = NOW - timedelta(days=5)
YAML = "name: c\nprovider: http://a\n"


def _inv(st, name, when, *, retrieval=False, cv=None):
    arts = []
    rid = None
    if retrieval:
        rid = f"{name}-ret"
        arts.append(Artifact(
            artifact_id=rid, kind="retrieval", content_type="text/plain",
            storage_backend="inline", text_content="ctx", created_at=when))
    st.save_invocation(
        Invocation(
            invocation_id=name, source="offline_run", target="t", started_at=when,
            status="pass", retrieval_artifact_id=rid,
            metadata_json=json.dumps({"contract_version_id": cv}) if cv else None,
        ),
        [], arts,
    )


def _ids(st, model, col):
    with Session(st.engine) as s:
        return {getattr(r, col) for r in s.exec(select(model)).all()}


def test_retrieval_artifact_pruned_with_its_invocation(tmp_path):
    st = SqliteStorage(f"sqlite:///{tmp_path}/p.db")
    _inv(st, "old", OLD, retrieval=True)
    _inv(st, "new", NEW, retrieval=True)
    res = prune_store(st, 30, now=NOW)
    assert res["counts"]["artifacts"] == 1
    assert _ids(st, ArtifactRecord, "artifact_id") == {"new-ret"}
    assert _ids(st, InvocationRecord, "invocation_id") == {"new"}


def test_contract_version_and_its_artifact_survive_pruning_its_invocations(tmp_path):
    st = SqliteStorage(f"sqlite:///{tmp_path}/p.db")
    cv = st.save_contract_version("c", YAML, contract_hash(YAML))
    _inv(st, "old", OLD, cv=cv.contract_version_id)
    prune_store(st, 30, now=NOW)
    assert _ids(st, InvocationRecord, "invocation_id") == set()
    assert _ids(st, ContractVersionRecord, "contract_version_id") == {cv.contract_version_id}
    assert cv.artifact_id in _ids(st, ArtifactRecord, "artifact_id")


def test_artifact_a_contract_version_references_is_kept_if_a_doomed_row_shares_it(tmp_path):
    st = SqliteStorage(f"sqlite:///{tmp_path}/p.db")
    cv = st.save_contract_version("c", YAML, contract_hash(YAML))
    _inv(st, "old", OLD)
    with Session(st.engine) as s:
        inv = s.get(InvocationRecord, "old")
        inv.request_artifact_id = cv.artifact_id
        s.add(inv)
        s.commit()
    prune_store(st, 30, now=NOW)
    assert _ids(st, InvocationRecord, "invocation_id") == set()
    assert cv.artifact_id in _ids(st, ArtifactRecord, "artifact_id")


def test_save_contract_version_is_idempotent_and_deterministic(tmp_path):
    st = SqliteStorage(f"sqlite:///{tmp_path}/p.db")
    h = contract_hash(YAML)
    a = st.save_contract_version("c", YAML, h)
    b = st.save_contract_version("c", YAML, h)
    assert a.contract_version_id == b.contract_version_id == contract_version_id(h)
    assert a.artifact_id == b.artifact_id
    assert len(_ids(st, ArtifactRecord, "artifact_id")) == 1
