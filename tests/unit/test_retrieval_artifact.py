"""A case's retrieval_context is stored as a retrieval artifact."""
from __future__ import annotations

import pytest

from core.dataset import Dataset
from core.plugins import make_manager
from core.config import ObservabilityConfig
from core.query import get_invocation_detail, list_invocations
from core.runner import Runner
from core.storage import SqliteStorage

SECRET = "sk-LIVEKEY1234567890"


def ds(**case):
    return Dataset(
        name="d", target="http://x", evaluators=[{"name": "contains", "substring": "ok"}],
        tests=[{"id": "t", "input": "i", **case}],
    )


async def _run(storage, dataset):
    async def call(i, t):
        return "ok"

    run = await Runner(pm=make_manager(), call_agent=call, storage=storage).execute(dataset)
    (inv,) = list_invocations(storage, run_id=run.run_id)
    return inv, get_invocation_detail(storage, inv.invocation_id)


@pytest.mark.asyncio
async def test_retrieval_context_stored_and_linked():
    st = SqliteStorage("sqlite:///:memory:")
    inv, detail = await _run(st, ds(retrieval_context="doc one"))
    assert inv.retrieval_artifact_id
    art = next(a for a in detail["artifacts"] if a.artifact_id == inv.retrieval_artifact_id)
    assert art.kind == "retrieval" and art.text_content == "doc one"


@pytest.mark.asyncio
async def test_no_retrieval_context_stores_nothing():
    st = SqliteStorage("sqlite:///:memory:")
    inv, detail = await _run(st, ds())
    assert inv.retrieval_artifact_id is None
    assert "retrieval" not in {a.kind for a in detail["artifacts"]}


@pytest.mark.asyncio
async def test_retrieval_artifact_redacted_and_capped():
    st = SqliteStorage(
        "sqlite:///:memory:",
        observability=ObservabilityConfig(
            redaction_patterns=[r"sk-[A-Za-z0-9]{8,}"], artifact_max_size_bytes=40
        ),
    )
    inv, detail = await _run(st, ds(retrieval_context=f"token {SECRET} " + "x" * 200))
    art = next(a for a in detail["artifacts"] if a.kind == "retrieval")
    assert SECRET not in art.text_content
    assert art.redacted
    assert len(art.text_content.encode()) <= 40 < art.size_bytes
