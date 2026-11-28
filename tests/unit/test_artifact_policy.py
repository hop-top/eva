"""SqliteStorage applies the observability policy to every artifact it writes."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from sqlmodel import Session, select

from core.config import ObservabilityConfig
from core.events import ToolCallEvent
from core.models import Artifact, Invocation
from core.storage import ArtifactRecord, SqliteStorage, ToolCallRecord

SECRET = "sk-LIVEKEY1234567890"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make(tmp_path, **obs):
    return SqliteStorage(
        f"sqlite:///{tmp_path}/p.db", observability=ObservabilityConfig(**obs)
    )


def art(kind, **kw):
    return Artifact(
        artifact_id=f"a-{kind}", kind=kind, content_type="text/plain",
        storage_backend="inline", created_at=NOW, **kw,
    )


def inv():
    return Invocation(
        invocation_id="i1", source="offline_run", target="t",
        started_at=NOW, status="pass",
    )


def rows(storage):
    with Session(storage.engine) as s:
        return {r.kind: r for r in s.exec(select(ArtifactRecord)).all()}


def event(**kw):
    base = dict(
        tool_name="t", args={"k": SECRET}, result=f"r {SECRET}", error=None,
        started_at=NOW, duration_ms=1,
    )
    base.update(kw)
    return ToolCallEvent(**base)


KINDS = ("request", "response", "reasoning")


def test_every_artifact_kind_is_redacted_before_it_is_stored(tmp_path):
    st = make(tmp_path, redaction_patterns=[r"sk-\w+"])
    st.save_invocation(
        inv(), [],
        [art("request", json_content=json.dumps({"k": SECRET})),
         art("response", text_content=f"a {SECRET}"),
         art("reasoning", text_content=f"b {SECRET}")],
    )
    st.save_tool_calls(
        "i1", [event(), event(args={}, raw_args=f"bad {SECRET}", result=None)]
    )
    got = rows(st)
    assert set(got) >= {*KINDS, "tool_args", "tool_result"}
    with Session(st.engine) as s:
        meta = [t.metadata_json for t in s.exec(select(ToolCallRecord)).all()]
    stored = json.dumps([[r.text_content, r.json_content] for r in got.values()] + meta)
    assert SECRET not in stored
    assert all(r.redacted for r in got.values())


def test_truncation_keeps_original_size_and_flags_nothing_else(tmp_path):
    st = make(tmp_path, artifact_max_size_bytes=5)
    st.save_invocation(inv(), [], [art("response", text_content="0123456789", size_bytes=10)])
    r = rows(st)["response"]
    assert r.text_content == "01234"
    assert r.size_bytes == 10
    assert r.redacted is False


def test_content_within_cap_keeps_writer_size(tmp_path):
    st = make(tmp_path, artifact_max_size_bytes=50)
    st.save_invocation(inv(), [], [art("response", text_content="abc", size_bytes=3)])
    r = rows(st)["response"]
    assert (r.text_content, r.size_bytes) == ("abc", 3)


def test_tool_artifacts_are_truncated(tmp_path):
    st = make(tmp_path, artifact_max_size_bytes=8)
    st.save_tool_calls("i1", [event(result="x" * 100)])
    got = rows(st)
    assert len(got["tool_result"].json_content) == 8
    assert got["tool_result"].size_bytes == 100
    assert len(got["tool_args"].json_content) == 8


def test_no_policy_stores_content_untouched(tmp_path):
    st = SqliteStorage(f"sqlite:///{tmp_path}/p.db")
    st.save_invocation(inv(), [], [art("response", text_content=SECRET)])
    r = rows(st)["response"]
    assert r.text_content == SECRET and not r.redacted
