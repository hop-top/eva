"""Multi-turn judge evaluation on /v1/contract/evaluate, /v1/contract/invoke, and /v1/proxy.

`litellm.acompletion` is always mocked; no request leaves the process.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, select

from core.llm import LiteLLMAdapter
from core.storage import InvocationRecord, SqliteStorage
from server.app import create_app
from server.contracts.registry import ContractRegistry
from server.gateway.proxy import ProxyResponse

HISTORY = [
    {"role": "user", "content": "My name is Ada and I live in Lyon."},
    {"role": "assistant", "content": "Nice to meet you, Ada!"},
    {"role": "user", "content": "Which city did I mention?"},
]

KNOWLEDGE_RETENTION = {
    "name": "knowledge_retention",
    "mode": "threshold",
    "min_score": 0.7,
}
ROLE_ADHERENCE = {
    "name": "role_adherence",
    "mode": "threshold",
    "min_score": 0.7,
    "persona": "concise support agent",
}
TURN_RELEVANCY = {
    "name": "turn_relevancy",
    "mode": "threshold",
    "min_score": 0.7,
}
RELEVANCE = {
    "name": "relevance",
    "mode": "threshold",
    "min_score": 0.7,
}


def _verdict(score: float, reasoning: str) -> str:
    return json.dumps({"reasoning": reasoning, "applicable": True, "score": score})


def _litellm_resp(
    content: str,
    *,
    model: str = "gpt-4o-mini",
    prompt_tokens: int = 120,
    completion_tokens: int = 30,
    total_tokens: int = 150,
):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage={
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
        model=model,
        _hidden_params={"custom_llm_provider": "openai"},
    )


@pytest.fixture(autouse=True)
def _reset_gateway(monkeypatch):
    for key in ("EVA_JUDGE_MODEL", "EVA_JUDGE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    yield
    from server.gateway import routes

    routes.set_judge_adapter(None)
    routes.set_storage(None)
    routes.set_registry(None)


def _adapter() -> LiteLLMAdapter:
    return LiteLLMAdapter("openai/gpt-4o-mini")


def _make_app(
    tmp_path: Path,
    evaluators: list[dict],
    *,
    history_field: str | None = None,
    prompt_field: str | None = None,
    adapter: LiteLLMAdapter | None = None,
    storage: SqliteStorage | None = None,
):
    data: dict = {
        "name": "multiturn",
        "provider": "http://agent.invalid/respond",
        "evaluators": evaluators,
    }
    if history_field is not None:
        data["history_field"] = history_field
    if prompt_field is not None:
        data["prompt_field"] = prompt_field
    contract_file = tmp_path / "multiturn.yaml"
    contract_file.write_text(yaml.dump(data))
    registry = ContractRegistry()
    registry.load_file(contract_file)
    kwargs: dict = {"registry": registry}
    if adapter is not None:
        kwargs["judge_adapter"] = adapter
    if storage is not None:
        kwargs["storage"] = storage
    return create_app(**kwargs)


def _proxy_specs(evaluators: list[dict]) -> list[dict]:
    return [
        {
            "name": e["name"],
            "mode": e.get("mode", "binary"),
            "min_score": e.get("min_score", 1.0),
            "config": {
                k: v for k, v in e.items() if k not in ("name", "mode", "min_score")
            },
        }
        for e in evaluators
    ]


def _all_judge_prompts(mock_acomp: AsyncMock) -> list[str]:
    return [
        json.dumps(call.kwargs["messages"])
        for call in mock_acomp.await_args_list
    ]


# --- /v1/contract/evaluate ---------------------------------------------------


@pytest.mark.asyncio
async def test_evaluate_with_messages_runs_multiturn_judges_and_infers_prompt(tmp_path):
    app = _make_app(
        tmp_path,
        [KNOWLEDGE_RETENTION, ROLE_ADHERENCE, TURN_RELEVANCY, RELEVANCE],
        adapter=_adapter(),
    )
    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.return_value = _litellm_resp(_verdict(0.95, "retained and in character"))
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/v1/contract/evaluate",
                json={
                    "contract": "multiturn",
                    "output": "Ahoy, Ada! Ye mentioned Lyon.",
                    "messages": HISTORY,
                    "persona": "pirate captain",
                },
            )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["eva_status"] == "pass"
    assert "skipped" not in body
    assert mock_acomp.await_count == 4

    prompts = _all_judge_prompts(mock_acomp)
    assert "user: My name is Ada and I live in Lyon." in prompts[0]
    assert "pirate captain" in prompts[1] and "concise support agent" not in prompts[1]
    assert "user: My name is Ada and I live in Lyon." in prompts[1]
    assert "Which city did I mention?" in prompts[2]
    assert "Which city did I mention?" in prompts[3]


@pytest.mark.asyncio
async def test_evaluate_with_messages_returns_422_on_violation(tmp_path):
    app = _make_app(
        tmp_path,
        [KNOWLEDGE_RETENTION, ROLE_ADHERENCE],
        adapter=_adapter(),
    )
    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.side_effect = [
            _litellm_resp(_verdict(0.2, "forgot city")),
            _litellm_resp(_verdict(0.9, "kept persona")),
        ]
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/v1/contract/evaluate",
                json={
                    "contract": "multiturn",
                    "output": "I do not know your city.",
                    "messages": HISTORY,
                },
            )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["eva_status"] == "contract_violation"
    assert "skipped" not in body
    (violation,) = body["violations"]
    assert violation["evaluator"] == "knowledge_retention"
    assert violation["score"] == pytest.approx(0.2)
    assert "forgot city" in violation["reason"]
    prompts = _all_judge_prompts(mock_acomp)
    assert "concise support agent" in prompts[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_payload", [{}, {"messages": []}])
async def test_evaluate_without_messages_skips_multiturn_judges_zero_llm_calls(
    tmp_path, extra_payload
):
    app = _make_app(
        tmp_path,
        [KNOWLEDGE_RETENTION, ROLE_ADHERENCE, {"name": "contains", "substring": "Lyon"}],
        adapter=_adapter(),
    )
    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/v1/contract/evaluate",
                json={
                    "contract": "multiturn",
                    "output": "You mentioned Lyon.",
                    **extra_payload,
                },
            )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["eva_status"] == "pass"
    assert body["skipped"] == [
        {"evaluator": "knowledge_retention", "reason": "needs conversation history"},
        {"evaluator": "role_adherence", "reason": "needs conversation history"},
    ]
    mock_acomp.assert_not_awaited()


@pytest.mark.asyncio
async def test_evaluate_without_judge_adapter_reports_no_judge_configured(tmp_path):
    app = _make_app(tmp_path, [KNOWLEDGE_RETENTION], adapter=None)
    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/v1/contract/evaluate",
                json={
                    "contract": "multiturn",
                    "output": "Lyon.",
                    "messages": HISTORY,
                },
            )
    assert resp.status_code == 200, resp.text
    assert resp.json()["skipped"] == [
        {"evaluator": "knowledge_retention", "reason": "no judge model configured"}
    ]
    mock_acomp.assert_not_awaited()


# --- /v1/contract/invoke -----------------------------------------------------


@pytest.mark.asyncio
async def test_invoke_extracts_contract_history_field_and_persists_judge_usage(tmp_path):
    storage = SqliteStorage(f"sqlite:///{tmp_path / 'eva.db'}")
    app = _make_app(
        tmp_path,
        [KNOWLEDGE_RETENTION, ROLE_ADHERENCE],
        history_field="messages",
        adapter=_adapter(),
        storage=storage,
    )
    agent_reply = json.dumps(
        {
            "answer": "You mentioned Lyon, Ada.",
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 25, "completion_tokens": 10, "total_tokens": 35},
        }
    )
    with (
        patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd,
        patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp,
    ):
        fwd.return_value = ProxyResponse(status_code=200, text=agent_reply, headers={})
        mock_acomp.side_effect = [
            _litellm_resp(_verdict(0.95, "remembered Lyon"), prompt_tokens=100, completion_tokens=20, total_tokens=120),
            _litellm_resp(_verdict(0.9, "in character"), prompt_tokens=110, completion_tokens=25, total_tokens=135),
        ]
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/v1/contract/invoke",
                json={
                    "contract": "multiturn",
                    "body": {"messages": HISTORY},
                },
            )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["eva_status"] == "pass"
    assert "skipped" not in body
    assert mock_acomp.await_count == 2
    prompts = _all_judge_prompts(mock_acomp)
    assert "user: My name is Ada and I live in Lyon." in prompts[0]
    assert "concise support agent" in prompts[1]
    assert "user: My name is Ada and I live in Lyon." in prompts[1]

    with Session(storage.engine) as session:
        invocations = list(session.exec(select(InvocationRecord)).all())
    assert len(invocations) == 1
    usage_rows = storage.get_usage_records(invocations[0].invocation_id)
    judge_rows = [u for u in usage_rows if u.scope == "evaluator_judge"]
    agent_rows = [u for u in usage_rows if u.scope == "agent"]
    assert len(judge_rows) == 2
    assert sum(u.total_tokens or 0 for u in judge_rows) == 255
    assert all(u.model == "gpt-4o-mini" for u in judge_rows)
    assert len(agent_rows) == 1
    assert agent_rows[0].total_tokens == 35


@pytest.mark.asyncio
async def test_invoke_request_history_field_and_persona_override_contract(tmp_path):
    app = _make_app(
        tmp_path,
        [KNOWLEDGE_RETENTION, ROLE_ADHERENCE],
        history_field="messages",
        adapter=_adapter(),
    )
    with (
        patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd,
        patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp,
    ):
        fwd.return_value = ProxyResponse(
            status_code=200, text="Indeed, Lyon it is.", headers={}
        )
        mock_acomp.return_value = _litellm_resp(_verdict(0.92, "great"))
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/v1/contract/invoke",
                json={
                    "contract": "multiturn",
                    "body": {"conversation": HISTORY},
                    "history_field": "conversation",
                    "persona": "victorian butler",
                },
            )
    assert resp.status_code == 200, resp.text
    assert "skipped" not in resp.json()
    assert mock_acomp.await_count == 2
    prompts = _all_judge_prompts(mock_acomp)
    assert "user: My name is Ada and I live in Lyon." in prompts[0]
    assert "victorian butler" in prompts[1]
    assert "concise support agent" not in prompts[1]


# --- /v1/proxy ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_extracts_history_field_and_evaluates_multiturn_judges(tmp_path):
    app = _make_app(tmp_path, [], adapter=_adapter())
    evaluators = [KNOWLEDGE_RETENTION, ROLE_ADHERENCE]
    with (
        patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd,
        patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp,
    ):
        fwd.return_value = ProxyResponse(
            status_code=200, text="I forgot everything.", headers={}
        )
        mock_acomp.side_effect = [
            _litellm_resp(_verdict(0.1, "did not recall Lyon")),
            _litellm_resp(_verdict(0.85, "stayed friendly")),
        ]
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/v1/proxy",
                json={
                    "target": "http://agent.invalid/respond",
                    "body": {"chat_log": HISTORY},
                    "evaluators": _proxy_specs(evaluators),
                    "history_field": "chat_log",
                    "persona": "friendly guide",
                },
            )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["eva_status"] == "contract_violation"
    assert "skipped" not in body
    (violation,) = body["violations"]
    assert violation["evaluator"] == "knowledge_retention"
    prompts = _all_judge_prompts(mock_acomp)
    assert "Lyon" in prompts[0]
    assert "friendly guide" in prompts[1]


# --- invalid history_field values -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["invoke", "proxy"])
@pytest.mark.parametrize(
    "body_payload",
    [
        {},
        {"messages": "not-a-list"},
        {"messages": 42},
        {"messages": {"role": "user", "content": "hi"}},
        {"messages": []},
        {"messages": ["raw-string-turn"]},
        {"messages": [{"role": "user"}]},
        {"messages": [{"role": "tool", "content": "invalid role"}]},
        {"messages": [{"role": "user", "content": 123}]},
    ],
)
async def test_invalid_history_field_skips_multiturn_without_crashing_other_evaluators(
    tmp_path, route, body_payload
):
    evaluators = [
        KNOWLEDGE_RETENTION,
        {"name": "contains", "substring": "OK"},
    ]
    app = _make_app(
        tmp_path,
        evaluators,
        history_field="messages",
        adapter=_adapter(),
    )
    with (
        patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd,
        patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp,
    ):
        fwd.return_value = ProxyResponse(status_code=200, text="status OK", headers={})
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            if route == "invoke":
                resp = await client.post(
                    "/v1/contract/invoke",
                    json={"contract": "multiturn", "body": body_payload},
                )
            else:
                resp = await client.post(
                    "/v1/proxy",
                    json={
                        "target": "http://agent.invalid/respond",
                        "body": body_payload,
                        "evaluators": _proxy_specs(evaluators),
                        "history_field": "messages",
                    },
                )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["eva_status"] == "pass"
    assert len(body["skipped"]) == 1
    skip = body["skipped"][0]
    assert skip["evaluator"] == "knowledge_retention"
    assert "messages" in skip["reason"]
    mock_acomp.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["invoke", "proxy"])
async def test_missing_history_field_setting_skips_multiturn_judges(tmp_path, route):
    evaluators = [
        KNOWLEDGE_RETENTION,
        {"name": "contains", "substring": "OK"},
    ]
    app = _make_app(
        tmp_path,
        evaluators,
        history_field=None,
        adapter=_adapter(),
    )
    with (
        patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd,
        patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp,
    ):
        fwd.return_value = ProxyResponse(status_code=200, text="status OK", headers={})
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            if route == "invoke":
                resp = await client.post(
                    "/v1/contract/invoke",
                    json={"contract": "multiturn", "body": {"messages": HISTORY}},
                )
            else:
                resp = await client.post(
                    "/v1/proxy",
                    json={
                        "target": "http://agent.invalid/respond",
                        "body": {"messages": HISTORY},
                        "evaluators": _proxy_specs(evaluators),
                    },
                )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["eva_status"] == "pass"
    assert len(body["skipped"]) == 1
    assert body["skipped"][0]["evaluator"] == "knowledge_retention"
    assert "conversation history" in body["skipped"][0]["reason"]
    mock_acomp.assert_not_awaited()
