# tests/server/test_gateway_contract_versions.py
"""Gateway contracts are versioned by content; invocations carry the version."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, select

from core.config import EvaConfig, ObservabilityConfig
from core.contract import contract_hash
from core.storage import (
    ArtifactRecord, ContractVersionRecord, InvocationRecord, SqliteStorage,
)
from server.app import create_app
from server.contracts.registry import ContractRegistry
from server.gateway import routes as gateway_routes

REPLY = json.dumps({"answer": "hello"})


def _doc(**extra):
    return {
        "name": "c", "provider": "http://agent/respond",
        "request_schema": {"type": "object"}, "evaluators": [], **extra,
    }


def _write(path, doc=None, text=None):
    path.write_text(text if text is not None else yaml.dump(doc or _doc()))
    return path


@pytest.fixture
def storage(tmp_path):
    return SqliteStorage(db_url=f"sqlite:///{tmp_path}/gw.db")


@pytest.fixture(autouse=True)
def _detach():
    yield
    gateway_routes.set_storage(None)
    gateway_routes.set_registry(None)
    gateway_routes.set_sample_rate(1.0)


def _rows(storage, model):
    with Session(storage.engine) as s:
        return s.exec(select(model)).all()


async def _invoke(app):
    from server.gateway.proxy import ProxyResponse

    with patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd:
        fwd.return_value = ProxyResponse(status_code=200, text=REPLY, headers={})
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post(
                "/v1/contract/invoke", json={"contract": "c", "body": {"q": "hi"}}
            )
    assert r.status_code == 200, r.text


def test_version_written_once_per_content_on_load(storage, tmp_path):
    f = _write(tmp_path / "c.yaml")
    reg = ContractRegistry()
    reg.load_file(f)
    create_app(registry=reg, storage=storage)
    (cv,) = _rows(storage, ContractVersionRecord)
    assert cv.contract_name == "c"
    assert cv.contract_hash == contract_hash(f.read_text())
    (art,) = [a for a in _rows(storage, ArtifactRecord) if a.kind == "contract"]
    assert cv.artifact_id == art.artifact_id
    assert yaml.safe_load(art.text_content) == _doc()

    reg.load_file(f)  # reload, same content
    create_app(registry=reg, storage=storage)
    assert len(_rows(storage, ContractVersionRecord)) == 1
    assert len(_rows(storage, ArtifactRecord)) == 1


def test_reformatting_keeps_version_changed_content_adds_one(storage, tmp_path):
    f = _write(tmp_path / "c.yaml")
    reg = ContractRegistry()
    create_app(registry=reg, storage=storage)
    reg.load_file(f)
    # same document, different key order and comments
    f.write_text("# note\n" + yaml.dump(_doc(), sort_keys=False))
    reg.load_file(f)
    assert len(_rows(storage, ContractVersionRecord)) == 1
    _write(f, _doc(prompt_field="q"))  # hot reload with new content
    reg.load_file(f)
    versions = _rows(storage, ContractVersionRecord)
    assert len(versions) == 2
    assert len({v.contract_version_id for v in versions}) == 2


def test_invalid_contract_writes_nothing(storage, tmp_path):
    f = _write(tmp_path / "bad.yaml", text="provider: x\n")
    reg = ContractRegistry()
    create_app(registry=reg, storage=storage)
    with pytest.raises(Exception):
        reg.load_file(f)
    assert _rows(storage, ContractVersionRecord) == []


@pytest.mark.asyncio
async def test_invocation_carries_contract_version_id(storage, tmp_path):
    f = _write(tmp_path / "c.yaml")
    reg = ContractRegistry()
    reg.load_file(f)
    app = create_app(registry=reg, storage=storage)
    await _invoke(app)
    _write(f, _doc(prompt_field="q"))
    reg.load_file(f)
    await _invoke(app)
    versions = {v.contract_hash: v for v in _rows(storage, ContractVersionRecord)}
    assert len(versions) == 2
    seen = [
        json.loads(i.metadata_json)["contract_version_id"]
        for i in sorted(_rows(storage, InvocationRecord), key=lambda i: i.started_at)
    ]
    first = versions[contract_hash(yaml.dump(_doc()))]
    second = versions[contract_hash(yaml.dump(_doc(prompt_field="q")))]
    assert seen == [first.contract_version_id, second.contract_version_id]


@pytest.mark.asyncio
async def test_unsampled_invocation_still_carries_version(storage, tmp_path):
    reg = ContractRegistry()
    reg.load_file(_write(tmp_path / "c.yaml"))
    cfg = EvaConfig(observability=ObservabilityConfig(sample_rate=0.0))
    app = create_app(registry=reg, storage=storage, config=cfg)
    await _invoke(app)
    (inv,) = _rows(storage, InvocationRecord)
    (cv,) = _rows(storage, ContractVersionRecord)
    assert json.loads(inv.metadata_json)["contract_version_id"] == cv.contract_version_id


@pytest.mark.asyncio
async def test_proxy_invocation_has_no_contract_version(storage):
    from server.gateway.proxy import ProxyResponse

    app = create_app(storage=storage)
    with patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd:
        fwd.return_value = ProxyResponse(status_code=200, text=REPLY, headers={})
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post(
                "/v1/proxy",
                json={"target": "http://agent/x", "body": {"q": "hi"}, "evaluators": []},
            )
    assert r.status_code == 200
    (inv,) = _rows(storage, InvocationRecord)
    assert inv.metadata_json is None
    assert _rows(storage, ContractVersionRecord) == []


def test_contract_yaml_artifact_is_redacted_under_policy(storage, tmp_path):
    secret = "sk-LIVEKEY1234567890"
    f = _write(tmp_path / "c.yaml", _doc(description=f"key {secret}"))
    reg = ContractRegistry()
    reg.load_file(f)
    cfg = EvaConfig(observability=ObservabilityConfig(redaction_patterns=[r"sk-[A-Za-z0-9]{8,}"]))
    create_app(registry=reg, storage=storage, config=cfg)
    (art,) = [a for a in _rows(storage, ArtifactRecord) if a.kind == "contract"]
    assert secret not in art.text_content and art.redacted
