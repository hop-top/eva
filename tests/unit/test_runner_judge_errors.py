"""Dataset runner judge error handling and context forwarding."""
from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.dataset import Dataset, EvaTestCase
from core.evaluators.judge_support import run_judge
from core.events import ToolCallEvent
from core.llm import LLMCompletion, LiteLLMAdapter
from core.models import Score
from core.plugins import make_manager
from core.runner import Runner
from tests.fake_chat_server import FakeChatServer


async def _fake_agent(prompt: str, target: str) -> str:
    return f"ok answer for {prompt}"


def _litellm_resp(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
        model="openai/judge-model",
    )


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _SelectiveFailingAdapter:
    """Fails when the prompt contains a trigger token, otherwise returns a score."""

    def __init__(self, fail_token: str, exc: Exception, ok_content: str = "0.9\ngood"):
        self.fail_token = fail_token
        self.exc = exc
        self.ok_content = ok_content
        self.calls: int = 0

    async def complete(self, messages, **kwargs):
        self.calls += 1
        text = " ".join(str(m.get("content", "")) for m in messages)
        if self.fail_token in text:
            raise self.exc
        return LLMCompletion(
            content=self.ok_content,
            provider="stub",
            model="stub-judge",
            usage={},
            raw_response=None,
        )


@pytest.mark.asyncio
async def test_run_judge_forwards_context_kwargs():
    captured: dict = {}

    class ContextJudge:
        async def evaluate(self, prompt: str, response: str, **context):
            captured["prompt"] = prompt
            captured["response"] = response
            captured["context"] = context
            return Score(value=0.75, reason="checked")

    event = ToolCallEvent(tool_name="search", args={"q": "eva"}, step_index=0)
    score = await run_judge(
        ContextJudge(),
        "prompt-1",
        "response-1",
        retrieval_context="doc snippet",
        tool_events=[event],
        expected_output="expected-1",
    )

    assert score.value == 0.75
    assert score.reason == "checked"
    assert captured == {
        "prompt": "prompt-1",
        "response": "response-1",
        "context": {
            "retrieval_context": "doc snippet",
            "tool_events": [event],
            "expected_output": "expected-1",
        },
    }


@pytest.mark.asyncio
async def test_run_judge_backwards_compatible_without_context():
    class MinimalJudge:
        async def evaluate(self, prompt: str, response: str):
            return Score(value=1.0, reason=f"{prompt}:{response}")

    score = await run_judge(MinimalJudge(), "p", "r")
    assert score.value == 1.0
    assert score.reason == "p:r"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc,expected_reason",
    [
        (RuntimeError("judge exploded\nsecond line"), "judge error: RuntimeError: judge exploded"),
        (TimeoutError("judge timed out"), "judge error: TimeoutError: judge timed out"),
    ],
)
async def test_dataset_judge_exception_records_zero_and_continues(exc, expected_reason):
    adapter = _SelectiveFailingAdapter(fail_token="FAIL_CASE", exc=exc)
    ds = Dataset(
        name="judge-errors",
        target="http://fake/agent",
        evaluators=[
            {"name": "task_completion", "mode": "threshold", "min_score": 0.5},
            {"name": "contains", "substring": "ok", "mode": "binary"},
        ],
        tests=[
            EvaTestCase(id="t1", input="FAIL_CASE prompt"),
            EvaTestCase(id="t2", input="GOOD_CASE prompt"),
        ],
    )

    run = await Runner(
        pm=make_manager(), call_agent=_fake_agent, llm_adapter=adapter
    ).execute(ds)

    assert adapter.calls == 4
    assert run.passed is False
    by_key = {(r.test_id, r.evaluator): r for r in run.results}
    assert set(by_key) == {
        ("t1", "task_completion"),
        ("t1", "contains"),
        ("t2", "task_completion"),
        ("t2", "contains"),
    }

    t1_judge = by_key[("t1", "task_completion")]
    assert t1_judge.score.value == 0.0
    assert t1_judge.passed is False
    assert t1_judge.score.reason == expected_reason
    assert by_key[("t1", "contains")].passed is True

    t2_judge = by_key[("t2", "task_completion")]
    assert t2_judge.score.value == 0.9
    assert t2_judge.passed is True
    assert by_key[("t2", "contains")].passed is True

    cases = {c.test_id: c for c in run.cases}
    assert cases["t1"].scored is True and cases["t1"].passed is False
    assert cases["t2"].scored is True and cases["t2"].passed is True


@pytest.mark.asyncio
async def test_dataset_litellm_acompletion_error_records_zero_and_continues():
    async def flaky_acompletion(*, model, messages, **kwargs):
        text = " ".join(str(m.get("content", "")) for m in messages)
        if "FAIL_CASE" in text:
            raise TimeoutError("litellm deadline exceeded")
        return _litellm_resp("0.85\nsolid")

    ds = Dataset(
        name="litellm-errors",
        target="http://fake/agent",
        evaluators=[{"name": "relevance", "mode": "threshold", "min_score": 0.5}],
        tests=[
            EvaTestCase(id="t1", input="FAIL_CASE"),
            EvaTestCase(id="t2", input="PASS_CASE"),
        ],
    )
    adapter = LiteLLMAdapter("openai/judge-model")

    with patch("litellm.acompletion", new_callable=AsyncMock, side_effect=flaky_acompletion):
        run = await Runner(
            pm=make_manager(), call_agent=_fake_agent, llm_adapter=adapter
        ).execute(ds)

    by_id = {r.test_id: r for r in run.results}
    assert set(by_id) == {"t1", "t2"}
    assert by_id["t1"].score.value == 0.0
    assert by_id["t1"].passed is False
    assert by_id["t1"].score.reason == "judge error: TimeoutError: litellm deadline exceeded"
    assert by_id["t2"].score.value == 0.85
    assert by_id["t2"].passed is True
    assert run.passed is False


@pytest.mark.asyncio
async def test_dataset_judge_http_500_does_not_abort_run():
    def reply(prompt: str) -> dict:
        if "BOOM_500" in prompt:
            return {"status": 500, "error": "judge overloaded"}
        return {"content": "0.9\nfits well"}

    ds = Dataset(
        name="http-500-judge",
        target="http://fake/agent",
        evaluators=[{"name": "relevance", "mode": "threshold", "min_score": 0.5}],
        tests=[
            EvaTestCase(id="t1", input="BOOM_500"),
            EvaTestCase(id="t2", input="HEALTHY_CASE"),
        ],
    )

    with FakeChatServer(reply) as srv:
        adapter = LiteLLMAdapter(
            "openai/judge-model",
            api_base=f"{srv.url}/v1",
            api_key="none",
            num_retries=0,
            timeout=5,
        )
        run = await Runner(
            pm=make_manager(),
            call_agent=_fake_agent,
            llm_adapter=adapter,
            concurrency="sequential",
        ).execute(ds)

    by_id = {r.test_id: r for r in run.results}
    assert set(by_id) == {"t1", "t2"}
    assert by_id["t1"].score.value == 0.0
    assert by_id["t1"].passed is False
    assert by_id["t1"].score.reason is not None
    assert by_id["t1"].score.reason.startswith("judge error: ")
    assert by_id["t2"].score.value == 0.9
    assert by_id["t2"].passed is True
    assert run.passed is False


@pytest.mark.asyncio
async def test_dataset_judge_unreachable_closed_port_does_not_abort_run():
    port = _closed_port()
    adapter = LiteLLMAdapter(
        "openai/judge-model",
        api_base=f"http://127.0.0.1:{port}/v1",
        api_key="none",
        num_retries=0,
        timeout=2,
    )
    ds = Dataset(
        name="unreachable-judge",
        target="http://fake/agent",
        evaluators=[
            {"name": "relevance", "mode": "threshold", "min_score": 0.5},
            {"name": "contains", "substring": "ok", "mode": "binary"},
        ],
        tests=[
            EvaTestCase(id="t1", input="first"),
            EvaTestCase(id="t2", input="second"),
        ],
    )

    run = await Runner(
        pm=make_manager(), call_agent=_fake_agent, llm_adapter=adapter
    ).execute(ds)

    by_key = {(r.test_id, r.evaluator): r for r in run.results}
    assert len(by_key) == 4
    for tid in ("t1", "t2"):
        judge_res = by_key[(tid, "relevance")]
        assert judge_res.score.value == 0.0
        assert judge_res.passed is False
        assert judge_res.score.reason is not None
        assert judge_res.score.reason.startswith("judge error: ")
        assert by_key[(tid, "contains")].passed is True
    assert run.passed is False


@pytest.mark.asyncio
async def test_dataset_judge_error_in_warn_mode_does_not_fail_run():
    adapter = _SelectiveFailingAdapter(
        fail_token="WARN_CASE", exc=ConnectionError("endpoint down")
    )
    ds = Dataset(
        name="warn-judge",
        target="http://fake/agent",
        evaluators=[{"name": "relevance", "mode": "warn"}],
        tests=[EvaTestCase(id="t1", input="WARN_CASE")],
    )

    run = await Runner(
        pm=make_manager(), call_agent=_fake_agent, llm_adapter=adapter
    ).execute(ds)

    assert run.passed is True
    assert len(run.results) == 1
    assert run.results[0].score.value == 0.0
    assert run.results[0].score.reason == "judge error: ConnectionError: endpoint down"
    assert run.results[0].passed is True


@pytest.mark.asyncio
async def test_dataset_runner_all_na_marks_case_unscored_and_records_skip():
    class _NAOnlyAdapter:
        async def complete(self, messages, **kwargs):
            return LLMCompletion(
                content='{"reasoning": "metric does not apply", "applicable": false}',
                provider="stub",
                model="stub-judge",
                usage={},
                raw_response=None,
            )

    ds = Dataset(
        name="all-na",
        target="http://fake/agent",
        evaluators=[{"name": "relevance", "mode": "threshold", "min_score": 0.8}],
        tests=[
            EvaTestCase(id="na_case", input="hello", metadata={"category": "chat"}),
        ],
    )

    run = await Runner(
        pm=make_manager(), call_agent=_fake_agent, llm_adapter=_NAOnlyAdapter()
    ).execute(ds)

    assert run.passed is True
    assert len(run.results) == 1
    assert run.results[0].passed is True
    assert run.results[0].score.metadata["applicable"] is False
    assert "na_case: all evaluators N/A" in run.skipped
    (outcome,) = run.cases
    assert outcome.test_id == "na_case"
    assert outcome.scored is False
    assert outcome.passed is False
    assert run.categories == {}


@pytest.mark.asyncio
async def test_dataset_runner_mixed_na_and_applicable_excludes_na_from_case_outcome():
    class _NAAdapter:
        async def complete(self, messages, **kwargs):
            return LLMCompletion(
                content='{"reasoning": "not applicable", "applicable": false, "score": 0.0}',
                provider="stub",
                model="stub-judge",
                usage={},
                raw_response=None,
            )

    ds = Dataset(
        name="mixed-na",
        target="http://fake/agent",
        evaluators=[
            {"name": "relevance", "mode": "binary"},
            {"name": "contains", "substring": "ok", "mode": "binary"},
        ],
        tests=[
            EvaTestCase(id="pass_case", input="p1", metadata={"category": "mix"}),
        ],
    )

    run = await Runner(
        pm=make_manager(), call_agent=_fake_agent, llm_adapter=_NAAdapter()
    ).execute(ds)

    assert run.passed is True
    assert "pass_case: all evaluators N/A" not in run.skipped
    (outcome,) = run.cases
    assert outcome.scored is True
    assert outcome.passed is True
    assert run.categories["mix"].passed == 1 and run.categories["mix"].total == 1

    ds_fail = Dataset(
        name="mixed-na-fail",
        target="http://fake/agent",
        evaluators=[
            {"name": "relevance", "mode": "binary"},
            {"name": "contains", "substring": "MISSING", "mode": "binary"},
        ],
        tests=[
            EvaTestCase(id="fail_case", input="p2", metadata={"category": "mix"}),
        ],
    )
    run_fail = await Runner(
        pm=make_manager(), call_agent=_fake_agent, llm_adapter=_NAAdapter()
    ).execute(ds_fail)
    assert run_fail.passed is False
    (fail_outcome,) = run_fail.cases
    assert fail_outcome.scored is True
    assert fail_outcome.passed is False


@pytest.mark.asyncio
async def test_dataset_runner_malformed_judge_retries_and_fails_with_zero():
    class _AlwaysGarbageAdapter:
        def __init__(self):
            self.calls = 0

        async def complete(self, messages, **kwargs):
            self.calls += 1
            return LLMCompletion(
                content="totally invalid judge output",
                provider="stub",
                model="stub-judge",
                usage={},
                raw_response=None,
            )

    adapter = _AlwaysGarbageAdapter()
    ds = Dataset(
        name="malformed-judge",
        target="http://fake/agent",
        evaluators=[{"name": "relevance", "mode": "threshold", "min_score": 0.5}],
        tests=[EvaTestCase(id="t1", input="p1")],
    )

    run = await Runner(
        pm=make_manager(), call_agent=_fake_agent, llm_adapter=adapter
    ).execute(ds)

    assert adapter.calls == 3
    assert run.passed is False
    assert run.results[0].score.value == 0.0
    assert run.results[0].passed is False
    assert run.results[0].score.reason.startswith("judge parse error:")
