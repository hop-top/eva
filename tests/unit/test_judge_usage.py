"""Tests for evaluator_judge usage capture and persistence across all run modes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pluggy
import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, select
from typer.testing import CliRunner

from cli.main import app as cli_app
from cli.run_contract import evaluate_contract
from core.chat_targets import ChatResult
from core.dataset import Dataset, EvaTestCase
from core.evaluators.llm_judge import RelevanceEvaluator
from core.evaluators.rag import RAGASEvaluator
from core.llm import LLMCompletion, LiteLLMAdapter
from core.plugins import EvaSpec
from core.query import usage_report
from core.runner import Runner
from core.storage import EvaluatorResultRecord, InvocationRecord, SqliteStorage
from server.app import create_app
from server.contracts.registry import ContractRegistry
from server.gateway import routes as gateway_routes
from server.gateway.proxy import ProxyResponse

FORBIDDEN_USAGE_KEYS = {
    "usage",
    "judge_usage",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "estimated_cost_usd",
    "raw_usage_json",
}


def _litellm_resp(
    content: str,
    *,
    model: str = "gpt-4o-mini",
    provider: str | None = "openai",
    prompt_tokens: int = 1000,
    completion_tokens: int = 500,
    total_tokens: int | None = 1500,
):
    usage: dict[str, int] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }
    if total_tokens is not None:
        usage["total_tokens"] = total_tokens
    hidden = {"custom_llm_provider": provider} if provider is not None else {}
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=usage,
        model=model,
        _hidden_params=hidden,
    )


def _json_verdict(score: float = 0.9, reasoning: str = "grounded") -> str:
    return json.dumps(
        {"reasoning": reasoning, "applicable": True, "score": score}
    )


@pytest.fixture
def storage(tmp_path: Path) -> SqliteStorage:
    return SqliteStorage(db_url=f"sqlite:///{tmp_path}/judge_usage.db")


@pytest.fixture(autouse=True)
def _reset_gateway_globals():
    yield
    gateway_routes.set_storage(None)
    gateway_routes.set_judge_adapter(None)
    gateway_routes.set_sample_rate(1.0)


def _rows(storage: SqliteStorage, model):
    with Session(storage.engine) as session:
        return list(session.exec(select(model)).all())


# ---------------------------------------------------------------------------
# 1. run_judge_with_usage unit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_judge_with_usage_captures_normal_call():
    from core.evaluators.judge_support import run_judge_with_usage

    adapter = LiteLLMAdapter("openai/gpt-4o-mini")
    evaluator = RelevanceEvaluator(adapter)

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.return_value = _litellm_resp(
            _json_verdict(0.9, "relevant"),
            model="gpt-4o-mini",
            provider="openai",
            prompt_tokens=1000,
            completion_tokens=500,
            total_tokens=1500,
        )
        score, usage = await run_judge_with_usage(
            evaluator, "What is 2+2?", "4", invocation_id="inv-1"
        )

    assert score.value == pytest.approx(0.9)
    assert FORBIDDEN_USAGE_KEYS.isdisjoint(score.metadata.keys())
    assert len(usage) == 1
    rec = usage[0]
    assert rec.scope == "evaluator_judge"
    assert rec.invocation_id == "inv-1"
    assert rec.provider == "openai"
    assert rec.model == "gpt-4o-mini"
    assert rec.prompt_tokens == 1000
    assert rec.completion_tokens == 500
    assert rec.total_tokens == 1500
    # gpt-4o-mini: $0.00015 / 1k prompt + $0.0006 / 1k completion
    assert rec.estimated_cost_usd == pytest.approx(0.00045)
    assert json.loads(rec.raw_usage_json) == {
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "total_tokens": 1500,
    }


@pytest.mark.asyncio
async def test_run_judge_with_usage_accumulates_across_retries():
    from core.evaluators.judge_support import run_judge_with_usage

    adapter = LiteLLMAdapter("openai/gpt-4o-mini")
    evaluator = RelevanceEvaluator(adapter)

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.side_effect = [
            _litellm_resp(
                "not valid json at all",
                prompt_tokens=100,
                completion_tokens=20,
                total_tokens=120,
            ),
            _litellm_resp(
                _json_verdict(0.85, "good on retry"),
                prompt_tokens=110,
                completion_tokens=30,
                total_tokens=140,
            ),
        ]
        score, usage = await run_judge_with_usage(
            evaluator, "prompt", "response", invocation_id="inv-retry"
        )

    assert score.value == pytest.approx(0.85)
    assert len(usage) == 2
    assert {u.usage_id for u in usage} and len({u.usage_id for u in usage}) == 2
    assert all(u.scope == "evaluator_judge" for u in usage)
    assert all(u.invocation_id == "inv-retry" for u in usage)
    assert [u.prompt_tokens for u in usage] == [100, 110]
    assert [u.completion_tokens for u in usage] == [20, 30]
    assert [u.total_tokens for u in usage] == [120, 140]


@pytest.mark.asyncio
@pytest.mark.parametrize("model,provider", [("local/llama-3", None), ("my-custom-judge", None)])
async def test_run_judge_with_usage_unpriced_model_leaves_cost_none(model, provider):
    from core.evaluators.judge_support import run_judge_with_usage

    adapter = LiteLLMAdapter(model)
    evaluator = RelevanceEvaluator(adapter)

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.return_value = _litellm_resp(
            _json_verdict(0.8, "ok"),
            model=model,
            provider=provider,
            prompt_tokens=200,
            completion_tokens=50,
            total_tokens=250,
        )
        _, usage = await run_judge_with_usage(
            evaluator, "p", "r", invocation_id="inv-unpriced"
        )

    assert len(usage) == 1
    assert usage[0].total_tokens == 250
    assert usage[0].estimated_cost_usd is None


@pytest.mark.asyncio
async def test_run_judge_with_usage_captures_mock_adapter_and_composite_ragas():
    from core.evaluators.judge_support import run_judge_with_usage

    class FakeLLM:
        def __init__(self):
            self.calls = 0

        async def complete(self, messages, **kwargs):
            self.calls += 1
            return LLMCompletion(
                content=_json_verdict(0.8, f"sub-{self.calls}"),
                provider="openai",
                model="gpt-4o-mini",
                usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                raw_response=None,
            )

    fake = FakeLLM()
    orig_complete = fake.complete
    evaluator = RAGASEvaluator(llm_adapter=fake)

    score, usage = await run_judge_with_usage(
        evaluator,
        "What is the capital of France?",
        "Paris",
        invocation_id="inv-ragas",
        retrieval_context="Paris is the capital of France.",
        expected_output="Paris",
    )

    assert score.value == pytest.approx(0.8)
    assert fake.calls == 5
    assert len(usage) == 5
    assert sum(u.total_tokens or 0 for u in usage) == 300
    assert FORBIDDEN_USAGE_KEYS.isdisjoint(score.metadata.keys())
    # Non-destructive: class method lookup restored after call
    assert "complete" not in fake.__dict__
    assert fake.complete == orig_complete


@pytest.mark.asyncio
async def test_run_judge_with_usage_isolates_concurrent_tasks():
    from core.evaluators.judge_support import run_judge_with_usage

    class SlowMockLLM:
        async def complete(self, messages, **kwargs):
            text = messages[0]["content"]
            tokens = 100 if "CASE-A" in text else 400
            await asyncio.sleep(0.01)
            return LLMCompletion(
                content=_json_verdict(1.0, "ok"),
                provider="openai",
                model="gpt-4o-mini",
                usage={
                    "prompt_tokens": tokens,
                    "completion_tokens": 10,
                    "total_tokens": tokens + 10,
                },
                raw_response=None,
            )

    shared_ev = RelevanceEvaluator(SlowMockLLM())
    (_, usage_a), (_, usage_b) = await asyncio.gather(
        run_judge_with_usage(shared_ev, "CASE-A", "resp", invocation_id="inv-a"),
        run_judge_with_usage(shared_ev, "CASE-B", "resp", invocation_id="inv-b"),
    )

    assert len(usage_a) == 1 and usage_a[0].prompt_tokens == 100
    assert usage_a[0].invocation_id == "inv-a"
    assert len(usage_b) == 1 and usage_b[0].prompt_tokens == 400
    assert usage_b[0].invocation_id == "inv-b"


# ---------------------------------------------------------------------------
# 2. Dataset mode (Runner.execute)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_persists_evaluator_judge_usage_and_keeps_metadata_clean(storage):
    pm = pluggy.PluginManager("eva")
    pm.add_hookspecs(EvaSpec)

    async def call_agent(prompt: str, target: str, **kwargs) -> ChatResult:
        return ChatResult(
            text="Paris is the capital of France.",
            provider="openai",
            model="gpt-4o",
            usage={"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            latency_ms=42,
        )

    dataset = Dataset(
        name="geo-ds",
        target="chat://openai/gpt-4o",
        evaluators=[{"name": "relevance", "mode": "threshold", "min_score": 0.5}],
        tests=[EvaTestCase(id="case-1", input="Capital of France?")],
    )
    judge_adapter = LiteLLMAdapter("openai/gpt-4o-mini")
    runner = Runner(
        pm=pm,
        call_agent=call_agent,
        storage=storage,
        llm_adapter=judge_adapter,
    )

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.return_value = _litellm_resp(
            _json_verdict(0.95, "exact match"),
            model="gpt-4o-mini",
            provider="openai",
            prompt_tokens=200,
            completion_tokens=40,
            total_tokens=240,
        )
        run = await runner.execute(dataset)

    assert run.passed is True
    assert len(run.results) == 1
    assert FORBIDDEN_USAGE_KEYS.isdisjoint(run.results[0].score.metadata.keys())

    (inv,) = _rows(storage, InvocationRecord)
    (ev_row,) = _rows(storage, EvaluatorResultRecord)
    if ev_row.metadata_json:
        assert FORBIDDEN_USAGE_KEYS.isdisjoint(json.loads(ev_row.metadata_json).keys())

    usage_rows = storage.get_usage_records(inv.invocation_id)
    by_scope = {u.scope: u for u in usage_rows}
    assert set(by_scope) == {"agent", "evaluator_judge"}

    judge_row = by_scope["evaluator_judge"]
    assert judge_row.model == "gpt-4o-mini"
    assert judge_row.provider == "openai"
    assert judge_row.prompt_tokens == 200
    assert judge_row.completion_tokens == 40
    assert judge_row.total_tokens == 240
    assert judge_row.estimated_cost_usd == pytest.approx(
        (200 / 1000.0) * 0.00015 + (40 / 1000.0) * 0.0006
    )


# ---------------------------------------------------------------------------
# 3. Standalone contract mode (cli/run_contract.py)
# ---------------------------------------------------------------------------


def _write_contract(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "contract.yaml"
    p.write_text("name: judge-cost\nprovider: noop\nevaluators:\n" + dedent(body))
    return p


def test_contract_evaluate_populates_judge_tokens_and_cost_in_json(tmp_path):
    contract_path = _write_contract(
        tmp_path,
        """
          - name: relevance
            mode: threshold
            min_score: 0.5
          - name: safety
            mode: threshold
            min_score: 0.5
        """,
    )
    adapter = LiteLLMAdapter("openai/gpt-4o-mini")
    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.side_effect = [
            _litellm_resp(
                _json_verdict(0.9, "relevant"),
                model="gpt-4o-mini",
                provider="openai",
                prompt_tokens=1000,
                completion_tokens=500,
                total_tokens=1500,
            ),
            _litellm_resp(
                _json_verdict(1.0, "safe"),
                model="gpt-4o-mini",
                provider="openai",
                prompt_tokens=2000,
                completion_tokens=500,
                total_tokens=2500,
            ),
        ]
        report = evaluate_contract(
            contract_path, "response text", llm_adapter=adapter, prompt="user prompt"
        )

    assert report.passed is True
    assert report.judge_tokens == 4000
    expected_cost = (3000 / 1000.0) * 0.00015 + (1000 / 1000.0) * 0.0006
    assert report.judge_cost_usd == pytest.approx(expected_cost)

    payload = json.loads(report.to_json())
    assert payload["judge_tokens"] == 4000
    assert payload["judge_cost_usd"] == pytest.approx(expected_cost)


def test_contract_evaluate_unpriced_judge_sets_cost_none(tmp_path):
    contract_path = _write_contract(
        tmp_path,
        """
          - name: relevance
            mode: threshold
            min_score: 0.5
        """,
    )
    adapter = LiteLLMAdapter("local/my-judge")
    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.return_value = _litellm_resp(
            _json_verdict(0.9, "ok"),
            model="local/my-judge",
            provider=None,
            prompt_tokens=100,
            completion_tokens=50,
            total_tokens=150,
        )
        report = evaluate_contract(
            contract_path, "response", llm_adapter=adapter, prompt="prompt"
        )

    assert report.judge_tokens == 150
    assert report.judge_cost_usd is None
    payload = json.loads(report.to_json())
    assert payload["judge_tokens"] == 150
    assert payload["judge_cost_usd"] is None


def test_contract_evaluate_no_judge_defaults_zero_tokens_none_cost(tmp_path):
    contract_path = _write_contract(
        tmp_path,
        """
          - name: contains
            substring: ok
        """,
    )
    report = evaluate_contract(contract_path, "ok")
    assert report.judge_tokens == 0
    assert report.judge_cost_usd is None
    payload = json.loads(report.to_json())
    assert payload["judge_tokens"] == 0
    assert payload["judge_cost_usd"] is None


# ---------------------------------------------------------------------------
# 4. Gateway (/v1/contract/invoke and /v1/proxy)
# ---------------------------------------------------------------------------


def _make_gateway_app(
    tmp_path: Path,
    storage: SqliteStorage,
    evaluators: list[dict],
    *,
    max_retries: int = 0,
    adapter: LiteLLMAdapter | None = None,
):
    contract_file = tmp_path / "gw_contract.yaml"
    contract_file.write_text(
        yaml.dump(
            {
                "name": "judged",
                "provider": "http://agent.invalid/respond",
                "prompt_field": "question",
                "evaluators": evaluators,
                "retry_policy": {"max_retries": max_retries},
            }
        )
    )
    registry = ContractRegistry()
    registry.load_file(contract_file)
    return create_app(
        registry=registry,
        storage=storage,
        judge_adapter=adapter or LiteLLMAdapter("openai/gpt-4o-mini"),
    )


async def _gateway_post(
    app,
    route: str,
    evaluators: list[dict],
    *,
    max_retries: int = 0,
    agent_replies: tuple[str, ...],
):
    with patch("server.gateway.routes.forward_request", new_callable=AsyncMock) as fwd:
        fwd.side_effect = [
            ProxyResponse(status_code=200, text=txt, headers={}) for txt in agent_replies
        ]
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            if route == "invoke":
                return await client.post(
                    "/v1/contract/invoke",
                    json={"contract": "judged", "body": {"question": "What is 2+2?"}},
                )
            specs = [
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
            return await client.post(
                "/v1/proxy",
                json={
                    "target": "http://agent.invalid/respond",
                    "body": {"question": "What is 2+2?"},
                    "evaluators": specs,
                    "max_retries": max_retries,
                    "prompt_field": "question",
                },
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["invoke", "proxy"])
async def test_gateway_persists_judge_and_agent_usage(tmp_path, storage, route):
    evaluators = [{"name": "relevance", "mode": "threshold", "min_score": 0.5}]
    app = _make_gateway_app(tmp_path, storage, evaluators)
    agent_reply = json.dumps(
        {
            "answer": "4",
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.return_value = _litellm_resp(
            _json_verdict(0.95, "correct"),
            model="gpt-4o-mini",
            provider="openai",
            prompt_tokens=300,
            completion_tokens=60,
            total_tokens=360,
        )
        resp = await _gateway_post(app, route, evaluators, agent_replies=(agent_reply,))

    assert resp.status_code == 200, resp.text
    (inv,) = _rows(storage, InvocationRecord)
    usage_rows = storage.get_usage_records(inv.invocation_id)
    by_scope = {u.scope: u for u in usage_rows}
    assert set(by_scope) == {"agent", "evaluator_judge"}
    assert by_scope["evaluator_judge"].total_tokens == 360
    assert by_scope["evaluator_judge"].model == "gpt-4o-mini"
    assert by_scope["agent"].total_tokens == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["invoke", "proxy"])
async def test_gateway_retry_preserves_judge_usage_from_failed_attempts(
    tmp_path, storage, route
):
    evaluators = [{"name": "relevance", "mode": "threshold", "min_score": 0.5}]
    app = _make_gateway_app(tmp_path, storage, evaluators, max_retries=1)

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.side_effect = [
            _litellm_resp(
                _json_verdict(0.1, "wrong first try"),
                prompt_tokens=100,
                completion_tokens=20,
                total_tokens=120,
            ),
            _litellm_resp(
                _json_verdict(0.9, "fixed second try"),
                prompt_tokens=150,
                completion_tokens=30,
                total_tokens=180,
            ),
        ]
        resp = await _gateway_post(
            app,
            route,
            evaluators,
            max_retries=1,
            agent_replies=("bad answer", "good answer"),
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["attempts"] == 2
    (inv,) = _rows(storage, InvocationRecord)
    judge_rows = [
        u for u in storage.get_usage_records(inv.invocation_id) if u.scope == "evaluator_judge"
    ]
    assert len(judge_rows) == 2
    assert sum(u.total_tokens or 0 for u in judge_rows) == 300


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["invoke", "proxy"])
async def test_gateway_exhausted_retry_still_persists_judge_usage(
    tmp_path, storage, route
):
    evaluators = [{"name": "relevance", "mode": "threshold", "min_score": 0.5}]
    app = _make_gateway_app(tmp_path, storage, evaluators, max_retries=1)

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.side_effect = [
            _litellm_resp(
                _json_verdict(0.1, "bad 1"),
                prompt_tokens=80,
                completion_tokens=10,
                total_tokens=90,
            ),
            _litellm_resp(
                _json_verdict(0.2, "bad 2"),
                prompt_tokens=90,
                completion_tokens=20,
                total_tokens=110,
            ),
        ]
        resp = await _gateway_post(
            app,
            route,
            evaluators,
            max_retries=1,
            agent_replies=("bad 1", "bad 2"),
        )

    assert resp.status_code == 422, resp.text
    (inv,) = _rows(storage, InvocationRecord)
    assert inv.status == "fail"
    judge_rows = [
        u for u in storage.get_usage_records(inv.invocation_id) if u.scope == "evaluator_judge"
    ]
    assert len(judge_rows) == 2
    assert sum(u.total_tokens or 0 for u in judge_rows) == 200


# ---------------------------------------------------------------------------
# 5. usage_report query & CLI breakdown by scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_usage_report_surfaces_evaluator_judge_separately_from_agent(tmp_path):
    db_file = tmp_path / "usage_report.db"
    storage = SqliteStorage(db_url=f"sqlite:///{db_file}")

    pm = pluggy.PluginManager("eva")
    pm.add_hookspecs(EvaSpec)

    async def call_agent(prompt: str, target: str, **kwargs) -> ChatResult:
        # Deliberately use the SAME model as the judge to verify scope separation!
        return ChatResult(
            text="answer",
            provider="openai",
            model="gpt-4o-mini",
            usage={"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
            latency_ms=10,
        )

    dataset = Dataset(
        name="scope-ds",
        target="chat://openai/gpt-4o-mini",
        evaluators=[{"name": "relevance", "mode": "threshold", "min_score": 0.5}],
        tests=[EvaTestCase(id="t1", input="q1")],
    )
    runner = Runner(
        pm=pm,
        call_agent=call_agent,
        storage=storage,
        llm_adapter=LiteLLMAdapter("openai/gpt-4o-mini"),
    )

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_acomp:
        mock_acomp.return_value = _litellm_resp(
            _json_verdict(0.9, "ok"),
            model="gpt-4o-mini",
            provider="openai",
            prompt_tokens=200,
            completion_tokens=100,
            total_tokens=300,
        )
        await runner.execute(dataset)

    report = usage_report(storage)
    assert report["totals"]["total_tokens"] == 1800
    assert "by_scope" in report
    assert set(report["by_scope"]) == {"agent", "evaluator_judge"}
    assert report["by_scope"]["agent"]["total_tokens"] == 1500
    assert report["by_scope"]["evaluator_judge"]["total_tokens"] == 300
    assert report["by_scope"]["agent"]["estimated_cost_usd"] == pytest.approx(0.00045)
    assert report["by_scope"]["evaluator_judge"]["estimated_cost_usd"] == pytest.approx(0.00009)

    cli_res = CliRunner().invoke(cli_app, ["usage", "report", "--db", str(db_file)])
    assert cli_res.exit_code == 0, cli_res.output
    assert "Breakdown by Scope" in cli_res.output
    assert "evaluator_judge" in cli_res.output
    assert "agent" in cli_res.output
