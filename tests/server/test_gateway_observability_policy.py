# tests/server/test_gateway_observability_policy.py
"""Gateway traffic is stored under the configured observability policy."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, select

from core.config import EvaConfig, ObservabilityConfig
from core.storage import ArtifactRecord, SqliteStorage, ToolCallRecord
from server.app import create_app
from server.gateway import routes as gateway_routes

SECRET = "sk-LIVEKEY1234567890"
PATTERN = r"sk-[A-Za-z0-9]{8,}"


@pytest.fixture
def storage(tmp_path):
    return SqliteStorage(db_url=f"sqlite:///{tmp_path}/gw_policy.db")


@pytest.fixture(autouse=True)
def _reset_gateway():
    gateway_routes.set_registry(None)
    yield
    gateway_routes.set_storage(None)
    gateway_routes.set_registry(None)
    gateway_routes.set_sample_rate(1.0)


def _app(storage, **obs):
    cfg = EvaConfig(observability=ObservabilityConfig(**obs))
    return create_app(config=cfg, storage=storage)


def _proxy_response(text: str):
    from server.gateway.proxy import ProxyResponse

    return ProxyResponse(status_code=200, text=text, headers={})


class _Sink(gateway_routes.EventSink):
    def __init__(self):
        super().__init__()
        self.emit_tool_call(
            "lookup", {"token": SECRET}, result=f"found {SECRET}", duration_ms=1
        )


async def _call(app, body):
    with patch("server.gateway.routes.EventSink", _Sink), patch(
        "server.gateway.routes.forward_request", new_callable=AsyncMock
    ) as fwd:
        fwd.return_value = _proxy_response(f"echo {SECRET} done")
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/v1/proxy",
                json={"target": "http://agent/chat", "body": body, "evaluators": []},
            )
    assert resp.status_code == 200, resp.text


def _artifacts(storage):
    with Session(storage.engine) as s:
        return {a.kind: a for a in s.exec(select(ArtifactRecord)).all()}


def _stored_blob(storage) -> str:
    with Session(storage.engine) as s:
        parts = [
            (a.text_content or "") + (a.json_content or "")
            for a in s.exec(select(ArtifactRecord)).all()
        ]
        parts += [t.metadata_json or "" for t in s.exec(select(ToolCallRecord)).all()]
    return "\n".join(parts)


@pytest.mark.asyncio
async def test_redaction_patterns_applied_to_every_gateway_artifact_kind(storage):
    app = _app(storage, redaction_patterns=[PATTERN])
    await _call(app, {"prompt": f"key {SECRET}"})

    arts = _artifacts(storage)
    assert set(arts) == {"request", "response", "tool_args", "tool_result"}
    assert SECRET not in _stored_blob(storage)
    for art in arts.values():
        assert art.redacted is True
        assert "[REDACTED]" in (art.text_content or art.json_content)


@pytest.mark.asyncio
async def test_no_patterns_stores_content_as_is(storage):
    await _call(_app(storage), {"prompt": f"key {SECRET}"})
    assert SECRET in _stored_blob(storage)
    assert all(a.redacted is False for a in _artifacts(storage).values())


@pytest.mark.asyncio
async def test_oversized_gateway_artifact_is_truncated_and_marked(storage):
    await _call(_app(storage, artifact_max_size_bytes=16), {"prompt": "x" * 500})

    req = _artifacts(storage)["request"]
    assert len(req.json_content.encode()) == 16
    assert req.size_bytes == len(json.dumps({"prompt": "x" * 500}).encode())
    resp = _artifacts(storage)["response"]
    assert len(resp.text_content.encode()) == 16
    assert resp.size_bytes == len(f"echo {SECRET} done".encode())


@pytest.mark.asyncio
async def test_secret_straddling_the_cut_is_still_redacted(storage):
    # Cut lands inside the secret: "echo sk-LIVE" would survive if the cut ran
    # before redaction.
    await _call(
        _app(storage, redaction_patterns=[PATTERN], artifact_max_size_bytes=12),
        {"p": 1},
    )
    resp = _artifacts(storage)["response"]
    assert "sk-" not in resp.text_content
    assert resp.text_content == "echo [REDACT"
