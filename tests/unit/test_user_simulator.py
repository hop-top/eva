from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from core.chat_targets import ChatResult, ChatToolCall
from core.costing import estimate_cost
from core.dataset import ConversationDataset
from core.llm import JudgeConfigError
from core.models import ConversationTestCase, Turn
from core.plugins import make_manager
from core.query import get_invocation_detail, list_invocations, usage_report
from core.runner import Runner
from core.storage import SqliteStorage
from core.user_simulator import DEFAULT_PERSONA, UserSimulator


def _make_completion(
    content: str | None,
    *,
    model: str = "openai/gpt-4o-mini",
    provider: str | None = "openai",
    usage: dict[str, Any] | None = None,
    omit_usage: bool = False,
) -> MagicMock:
    comp = MagicMock()
    comp.content = content
    comp.model = model
    comp.provider = provider
    if omit_usage:
        comp.usage = None
    elif usage is not None:
        comp.usage = usage
    else:
        comp.usage = {
            "prompt_tokens": 100,
            "completion_tokens": 25,
            "total_tokens": 125,
        }
    return comp


def _verdict(score: float, reasoning: str = "ok", applicable: bool = True) -> str:
    return json.dumps(
        {"reasoning": reasoning, "applicable": applicable, "score": score}
    )


def _make_router_llm(
    sim_replies: list[str | Exception],
    judge_reply: str | None = None,
    *,
    sim_model: str = "openai/gpt-4o-mini",
    sim_provider: str | None = "openai",
    judge_model: str = "openai/gpt-4o",
    judge_provider: str | None = "openai",
) -> AsyncMock:
    """Mock LLM adapter routing simulator prompts vs judge prompts."""
    mock = AsyncMock()
    sim_iter = iter(sim_replies)
    sim_prompts: list[str] = []
    judge_prompts: list[str] = []

    async def _complete(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        prompt_text = "\n".join(str(m.get("content", "")) for m in messages)
        if "Reply with JSON only:" in prompt_text:
            judge_prompts.append(prompt_text)
            return _make_completion(
                judge_reply or _verdict(0.95, "solid"),
                model=judge_model,
                provider=judge_provider,
                usage={
                    "prompt_tokens": 40,
                    "completion_tokens": 15,
                    "total_tokens": 55,
                },
            )
        sim_prompts.append(prompt_text)
        nxt = next(sim_iter)
        if isinstance(nxt, Exception):
            raise nxt
        return _make_completion(
            nxt,
            model=sim_model,
            provider=sim_provider,
            usage={
                "prompt_tokens": 60,
                "completion_tokens": 12,
                "total_tokens": 72,
            },
        )

    mock.complete = AsyncMock(side_effect=_complete)
    mock.sim_prompts = sim_prompts
    mock.judge_prompts = judge_prompts
    return mock


# ---------------------------------------------------------------------------
# UserSimulator unit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_simulator_next_turn_returns_message_and_priced_usage():
    llm = AsyncMock()
    seen_messages: list[list[dict[str, Any]]] = []

    async def _complete(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        seen_messages.append(messages)
        return _make_completion(
            "  Could you refund order 42 please?  ",
            model="openai/gpt-4o-mini",
            provider="openai",
            usage={
                "prompt_tokens": 200,
                "completion_tokens": 50,
                "total_tokens": 250,
            },
        )

    llm.complete = AsyncMock(side_effect=_complete)
    sim = UserSimulator(llm)

    msg, usage = await sim.next_turn(
        persona="frustrated customer",
        goal="Get a refund for order 42",
        history=[],
        invocation_id="inv-1",
    )

    assert DEFAULT_PERSONA == "helpful user"
    assert msg == "Could you refund order 42 please?"
    assert usage is not None
    assert usage.scope == "user_simulator"
    assert usage.invocation_id == "inv-1"
    assert usage.provider == "openai"
    assert usage.model == "openai/gpt-4o-mini"
    assert usage.prompt_tokens == 200
    assert usage.completion_tokens == 50
    assert usage.total_tokens == 250
    assert usage.estimated_cost_usd == pytest.approx(
        estimate_cost("openai", "openai/gpt-4o-mini", 200, 50)
    )
    assert json.loads(usage.raw_usage_json or "{}")["total_tokens"] == 250

    prompt_blob = "\n".join(m["content"] for m in seen_messages[0])
    assert "frustrated customer" in prompt_blob
    assert "Get a refund for order 42" in prompt_blob
    assert "(start of conversation)" in prompt_blob
    assert "DONE" in prompt_blob


@pytest.mark.asyncio
async def test_user_simulator_next_turn_unpriced_model_and_empty_usage():
    llm = AsyncMock()
    llm.complete = AsyncMock(
        side_effect=[
            _make_completion(
                "Tell me more.",
                model="local/llama-custom",
                provider="local",
                usage={"prompt_tokens": 80, "completion_tokens": 10},
            ),
            _make_completion(
                "Follow up without usage.",
                model="openai/gpt-4o-mini",
                provider="openai",
                usage={},
            ),
            _make_completion(
                "Follow up with None usage.",
                model="openai/gpt-4o-mini",
                provider="openai",
                omit_usage=True,
            ),
        ]
    )
    sim = UserSimulator(llm)

    msg1, usage1 = await sim.next_turn(
        persona=DEFAULT_PERSONA,
        goal="Learn about pricing",
        history=[
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello!"},
        ],
        invocation_id="inv-2",
    )
    assert msg1 == "Tell me more."
    assert usage1 is not None
    assert usage1.scope == "user_simulator"
    assert usage1.estimated_cost_usd is None
    assert usage1.total_tokens == 90

    first_prompt = "\n".join(m["content"] for m in llm.complete.call_args_list[0].args[0])
    assert "user: Hi" in first_prompt
    assert "assistant: Hello!" in first_prompt

    msg2, usage2 = await sim.next_turn(DEFAULT_PERSONA, "Goal", [])
    assert msg2 == "Follow up without usage."
    assert usage2 is None

    msg3, usage3 = await sim.next_turn(DEFAULT_PERSONA, "Goal", [])
    assert msg3 == "Follow up with None usage."
    assert usage3 is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["DONE", "done", "  Done  ", "", "   ", None])
async def test_user_simulator_next_turn_returns_none_on_done_and_empty(reply: str | None):
    llm = AsyncMock()
    llm.complete = AsyncMock(
        return_value=_make_completion(
            reply,
            model="openai/gpt-4o-mini",
            provider="openai",
            usage={"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35},
        )
    )
    sim = UserSimulator(llm)

    msg, usage = await sim.next_turn(
        persona="curious user",
        goal="Check order status",
        history=[
            {"role": "user", "content": "Where is order 7?"},
            {"role": "assistant", "content": "Order 7 was delivered today."},
        ],
        invocation_id="inv-done",
    )

    assert msg is None
    assert usage is not None
    assert usage.scope == "user_simulator"
    assert usage.invocation_id == "inv-done"
    assert usage.total_tokens == 35


# ---------------------------------------------------------------------------
# Runner.execute_conversation goal-driven loop tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_goal_driven_alternates_stops_on_done_and_runs_judges():
    seen_histories: list[list[dict[str, str]]] = []
    target_replies = [
        ChatResult(
            text="I found order 99. Do you want me to cancel it?",
            provider="openai",
            model="gpt-4o-mini",
            usage={"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
            tool_calls=[ChatToolCall(name="lookup_order", args={"id": "99"})],
        ),
        ChatResult(
            text="Order 99 has been cancelled.",
            provider="openai",
            model="gpt-4o-mini",
            usage={"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100},
            tool_calls=[ChatToolCall(name="cancel_order", args={"id": "99"})],
        ),
    ]

    async def fake_agent(prompt: str, target: str, messages=None):
        seen_histories.append([dict(m) for m in messages])
        return target_replies[len(seen_histories) - 1]

    llm = _make_router_llm(
        sim_replies=[
            "Please cancel my order 99.",
            "Yes, go ahead and cancel it now.",
            "DONE",
        ],
        judge_reply=_verdict(0.92, "good"),
    )

    ds = ConversationDataset(
        name="goal-cancel",
        target="http://fake/agent",
        evaluators=[
            {"name": "turn_relevancy", "mode": "threshold", "min_score": 0.7},
            {"name": "knowledge_retention", "mode": "threshold", "min_score": 0.7},
            {"name": "conversation_completeness", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="c-goal",
                persona="impatient buyer",
                goal="Cancel order 99",
                max_turns=6,
            )
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=llm)
    run = await runner.execute(ds)

    assert run.passed is True
    assert len(seen_histories) == 2
    assert len(llm.sim_prompts) == 3
    assert "impatient buyer" in llm.sim_prompts[0]
    assert "Cancel order 99" in llm.sim_prompts[0]
    assert seen_histories[0] == [
        {"role": "user", "content": "Please cancel my order 99."},
    ]
    assert seen_histories[1] == [
        {"role": "user", "content": "Please cancel my order 99."},
        {"role": "assistant", "content": "I found order 99. Do you want me to cancel it?"},
        {"role": "user", "content": "Yes, go ahead and cancel it now."},
    ]

    result_keys = [(r.evaluator, r.turn_index) for r in run.results]
    assert result_keys == [
        ("turn_relevancy", 0),
        ("turn_relevancy", 1),
        ("knowledge_retention", None),
        ("conversation_completeness", None),
    ]
    assert all(r.passed for r in run.results)


@pytest.mark.asyncio
async def test_runner_goal_driven_enforces_max_turns_cap():
    target_calls: list[str] = []

    async def fake_agent(prompt: str, target: str, messages=None):
        target_calls.append(prompt)
        return f"reply-to:{prompt}"

    llm = _make_router_llm(
        sim_replies=["turn 1", "turn 2", "turn 3", "turn 4", "turn 5"],
        judge_reply=_verdict(0.85, "ok"),
    )

    ds = ConversationDataset(
        name="cap-conv",
        target="http://fake/agent",
        evaluators=[
            {"name": "conversation_completeness", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="c-cap",
                goal="Keep asking questions",
                max_turns=3,
            )
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=llm)
    run = await runner.execute(ds)

    assert run.passed is True
    assert target_calls == ["turn 1", "turn 2", "turn 3"]
    assert len(llm.sim_prompts) == 3
    assert DEFAULT_PERSONA in llm.sim_prompts[0]
    assert len(run.results) == 1
    assert run.results[0].evaluator == "conversation_completeness"
    assert run.results[0].turn_index is None


@pytest.mark.asyncio
async def test_runner_goal_driven_seeds_initial_turns_verbatim_before_simulator(
    tmp_path: Path,
):
    storage = SqliteStorage(f"sqlite:///{tmp_path}/seeded-goal.db")
    seen_histories: list[list[dict[str, str]]] = []

    async def fake_agent(prompt: str, target: str, messages=None):
        seen_histories.append([dict(m) for m in messages])
        return "Invoice #555 has been corrected."

    llm = _make_router_llm(
        sim_replies=["It is invoice #555.", "DONE"],
        judge_reply=_verdict(0.95, "complete"),
    )

    ds = ConversationDataset(
        name="seeded-goal",
        target="http://fake/agent",
        evaluators=[
            {"name": "conversation_completeness", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="c-seeded-goal",
                goal="Get invoice #555 corrected",
                max_turns=4,
                turns=[
                    Turn(role="system", content="You are billing support."),
                    Turn(role="user", content="My invoice is wrong."),
                    Turn(role="assistant", content="What is your invoice number?"),
                ],
            )
        ],
    )

    runner = Runner(
        pm=make_manager(),
        call_agent=fake_agent,
        llm_adapter=llm,
        storage=storage,
    )
    run = await runner.execute(ds)

    assert run.passed is True
    # Target was NOT called for the pre-seeded user turn; only for the simulated turn.
    assert len(seen_histories) == 1
    assert seen_histories[0] == [
        {"role": "system", "content": "You are billing support."},
        {"role": "user", "content": "My invoice is wrong."},
        {"role": "assistant", "content": "What is your invoice number?"},
        {"role": "user", "content": "It is invoice #555."},
    ]
    assert "user: My invoice is wrong." in llm.sim_prompts[0]
    assert "assistant: What is your invoice number?" in llm.sim_prompts[0]

    invs = list_invocations(storage, run_id=run.run_id)
    detail = get_invocation_detail(storage, invs[0].invocation_id)
    transcript_arts = [a for a in detail["artifacts"] if a.kind == "transcript"]
    assert len(transcript_arts) == 1
    assert json.loads(transcript_arts[0].json_content) == [
        {"role": "system", "content": "You are billing support."},
        {"role": "user", "content": "My invoice is wrong."},
        {"role": "assistant", "content": "What is your invoice number?"},
        {"role": "user", "content": "It is invoice #555."},
        {"role": "assistant", "content": "Invoice #555 has been corrected."},
    ]


@pytest.mark.asyncio
async def test_runner_goal_driven_without_llm_adapter_raises_before_any_target_call():
    called: list[str] = []

    async def fake_agent(prompt: str, target: str, messages=None):
        called.append(prompt)
        return "should never run"

    ds = ConversationDataset(
        name="no-llm-goal",
        target="http://fake/agent",
        evaluators=[{"name": "contains", "substring": "ok", "mode": "binary"}],
        tests=[
            ConversationTestCase(
                id="c-scripted-first",
                turns=[Turn(role="user", content="hello")],
            ),
            ConversationTestCase(
                id="c-goal-second",
                goal="Book a flight",
                max_turns=3,
            ),
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=None)
    with pytest.raises(JudgeConfigError, match="EVA_JUDGE_MODEL"):
        await runner.execute(ds)

    assert called == []


@pytest.mark.asyncio
async def test_runner_superseded_goal_case_does_not_require_llm_adapter():
    async def fake_agent(prompt: str, target: str, messages=None):
        return "ok"

    ds = ConversationDataset(
        name="superseded-goal",
        target="http://fake/agent",
        append_only=True,
        evaluators=[{"name": "contains", "substring": "ok", "mode": "binary"}],
        tests=[
            ConversationTestCase(
                id="c-old-goal",
                goal="Old goal",
            ),
            ConversationTestCase(
                id="c-new-scripted",
                supersedes="c-old-goal",
                turns=[Turn(role="user", content="ping")],
            ),
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=None)
    run = await runner.execute(ds)
    assert run.passed is True


def test_cli_run_goal_driven_without_judge_model_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cli.main import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EVA_JUDGE_MODEL", raising=False)
    monkeypatch.delenv("EVA_JUDGE_BASE_URL", raising=False)

    ds_file = tmp_path / "goal.yaml"
    ds_file.write_text(
        yaml.safe_dump(
            {
                "name": "cli-goal-no-judge",
                "target": "http://fake/agent",
                "evaluators": [
                    {"name": "contains", "substring": "done", "mode": "binary"}
                ],
                "tests": [
                    {
                        "id": "g1",
                        "goal": "Reset my password",
                        "max_turns": 3,
                    }
                ],
            }
        )
    )

    posted: list[Any] = []

    class _FailIfCalledClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict):
            posted.append(json)
            raise AssertionError("target must not be called without judge model")

    monkeypatch.setattr(httpx, "AsyncClient", _FailIfCalledClient)

    res = CliRunner().invoke(app, ["run", "--dataset", str(ds_file), "--no-tui"])
    assert res.exit_code == 2, res.output
    assert "EVA_JUDGE_MODEL" in res.output
    assert posted == []

    res_json = CliRunner().invoke(
        app, ["run", "--dataset", str(ds_file), "--format", "json"]
    )
    assert res_json.exit_code == 2, res_json.output
    assert "EVA_JUDGE_MODEL" in res_json.output
    assert posted == []


@pytest.mark.asyncio
async def test_runner_goal_driven_simulator_error_isolates_failure_to_case(
    tmp_path: Path,
):
    storage = SqliteStorage(f"sqlite:///{tmp_path}/sim-err.db")

    async def fake_agent(prompt: str, target: str, messages=None):
        return f"answered:{prompt}"

    llm = _make_router_llm(
        sim_replies=[
            "first message",
            RuntimeError("simulator gateway timeout"),
            "healthy question",
            "DONE",
        ],
        judge_reply=_verdict(0.9, "good"),
    )

    ds = ConversationDataset(
        name="sim-err-conv",
        target="http://fake/agent",
        evaluators=[
            {"name": "knowledge_retention", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(id="c-sim-fail", goal="Goal A", max_turns=4),
            ConversationTestCase(id="c-sim-ok", goal="Goal B", max_turns=4),
        ],
    )

    runner = Runner(
        pm=make_manager(),
        call_agent=fake_agent,
        llm_adapter=llm,
        storage=storage,
        concurrency="sequential",
    )
    run = await runner.execute(ds)

    assert run.passed is False
    fail_results = [r for r in run.results if r.test_id == "c-sim-fail"]
    assert any(
        r.evaluator == "user_simulator"
        and not r.passed
        and "simulator gateway timeout" in (r.score.reason or "")
        for r in fail_results
    )
    assert not any(r.evaluator == "knowledge_retention" for r in fail_results)

    ok_results = [r for r in run.results if r.test_id == "c-sim-ok"]
    assert len(ok_results) == 1
    assert ok_results[0].evaluator == "knowledge_retention"
    assert ok_results[0].passed is True


@pytest.mark.asyncio
async def test_storage_persists_user_simulator_usage_and_usage_report_separates_scopes(
    tmp_path: Path,
):
    storage = SqliteStorage(f"sqlite:///{tmp_path}/usage-scopes.db")

    turn_counter = {"n": 0}

    async def fake_agent(prompt: str, target: str, messages=None):
        i = turn_counter["n"]
        turn_counter["n"] += 1
        return ChatResult(
            text=f"agent-reply-{i}",
            provider="openai",
            model="gpt-4o-mini",
            usage={
                "prompt_tokens": 100 + i * 10,
                "completion_tokens": 20,
                "total_tokens": 120 + i * 10,
            },
            latency_ms=35,
        )

    llm = _make_router_llm(
        sim_replies=["First question", "Second question", "DONE"],
        judge_reply=_verdict(0.95, "great"),
        sim_model="openai/gpt-4o-mini",
        judge_model="openai/gpt-4o",
    )

    ds = ConversationDataset(
        name="scope-usage-conv",
        target="http://fake/agent",
        evaluators=[
            {"name": "turn_relevancy", "mode": "threshold", "min_score": 0.7},
            {"name": "knowledge_retention", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="c-scopes",
                persona="detail-oriented shopper",
                goal="Ask two questions and finish",
                max_turns=5,
            )
        ],
    )

    runner = Runner(
        pm=make_manager(),
        call_agent=fake_agent,
        llm_adapter=llm,
        storage=storage,
    )
    run = await runner.execute(ds)
    storage.save_run(run)

    assert run.passed is True
    invs = list_invocations(storage, run_id=run.run_id)
    assert len(invs) == 1
    detail = get_invocation_detail(storage, invs[0].invocation_id)

    scopes = [u.scope for u in detail["usage_records"]]
    assert scopes.count("agent") == 2
    assert scopes.count("user_simulator") == 3  # 2 user turns + 1 DONE turn
    assert scopes.count("evaluator_judge") == 3  # 2 per-turn + 1 conversation-level

    report = usage_report(storage, dataset="scope-usage-conv")
    assert set(report["by_scope"].keys()) == {
        "agent",
        "user_simulator",
        "evaluator_judge",
    }
    assert report["by_scope"]["agent"]["total_tokens"] == 120 + 130
    assert report["by_scope"]["user_simulator"]["total_tokens"] == 3 * 72
    assert report["by_scope"]["evaluator_judge"]["total_tokens"] == 3 * 55
    assert report["by_scope"]["user_simulator"]["priced_records"] == 3
    assert report["by_scope"]["user_simulator"]["unpriced_records"] == 0
    assert report["by_scope"]["user_simulator"]["estimated_cost_usd"] > 0
