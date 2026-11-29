"""Per-case judge input gating and tool expectation fields in dataset mode."""
from __future__ import annotations

import hashlib
import json
from unittest.mock import AsyncMock

import pytest

from core.chat_targets import ChatResult, ChatToolCall
from core.dataset import Dataset, EvaTestCase, case_hash, load_dataset
from core.evaluators.judge_support import case_missing_input_reason
from core.events import ToolCallEvent
from core.llm import LLMCompletion
from core.plugins import make_manager
from core.runner import Runner


def _stub_llm(content: str = "0.9\nlooked good"):
    llm = AsyncMock()
    llm.complete = AsyncMock(
        return_value=LLMCompletion(
            content=content,
            provider="stub",
            model="stub-judge",
            usage={},
            raw_response=None,
        )
    )
    return llm


async def _plain_agent(prompt: str, target: str) -> str:
    return f"answer for {prompt}"


# ---- dataset fields & case_hash -----------------------------------------


def test_eva_test_case_parses_expected_tools_and_args(tmp_path):
    case = EvaTestCase(
        id="tc1",
        input="find docs",
        expected_tools=["search", "fetch"],
        expected_args={"search": {"q": "eva"}, "fetch": {"url": "https://example.com"}},
    )
    assert case.expected_tools == ["search", "fetch"]
    assert case.expected_args == {
        "search": {"q": "eva"},
        "fetch": {"url": "https://example.com"},
    }

    p = tmp_path / "suite.jsonl"
    p.write_text(
        json.dumps({
            "id": "tc1",
            "input": "find docs",
            "expected_tools": ["search"],
            "expected_args": {"search": {"q": "eva"}},
        }) + "\n"
    )
    ds = load_dataset(p, target="http://fake/agent")
    assert ds.tests[0].expected_tools == ["search"]
    assert ds.tests[0].expected_args == {"search": {"q": "eva"}}


def test_case_hash_byte_identical_when_expected_fields_omitted():
    expected_sha = hashlib.sha256(
        b'{"id":"c1","input":"hello"}'
    ).hexdigest()
    base = EvaTestCase(id="c1", input="hello")
    explicit_none = EvaTestCase(
        id="c1", input="hello", expected_tools=None, expected_args=None
    )

    assert case_hash(base) == expected_sha
    assert case_hash(explicit_none) == expected_sha
    assert case_hash({"id": "c1", "input": "hello"}) == expected_sha


def test_case_hash_changes_when_expected_tools_or_args_set():
    base = case_hash(EvaTestCase(id="c1", input="hello"))
    with_tools = case_hash(
        EvaTestCase(id="c1", input="hello", expected_tools=["search"])
    )
    with_args = case_hash(
        EvaTestCase(id="c1", input="hello", expected_args={"search": {"q": "eva"}})
    )
    with_both = case_hash(
        EvaTestCase(
            id="c1",
            input="hello",
            expected_tools=["search"],
            expected_args={"search": {"q": "eva"}},
        )
    )

    assert with_tools != base
    assert with_args != base
    assert with_both != with_tools
    assert with_both != with_args


# ---- case_missing_input_reason ------------------------------------------


@pytest.mark.parametrize("name", ["relevance", "hallucination", "rag:faithfulness", "unknown"])
def test_case_missing_input_reason_none_for_prompt_only_or_unknown(name):
    assert case_missing_input_reason(name, {}, {}) is None


@pytest.mark.parametrize(
    "name",
    ["tool_correctness", "argument_correctness", "tool_use", "step_efficiency"],
)
def test_case_missing_input_reason_tool_events(name):
    assert case_missing_input_reason(name, {}, {"tool_events": []}) == "needs tool events"
    assert case_missing_input_reason(name, {}, {}) == "needs tool events"
    ev = ToolCallEvent(tool_name="search", args={"q": "x"}, step_index=0)
    assert case_missing_input_reason(name, {}, {"tool_events": [ev]}) is None


def test_case_missing_input_reason_plan_adherence():
    assert case_missing_input_reason("plan_adherence", {}, {}) == "needs planned steps"
    assert (
        case_missing_input_reason("plan_adherence", {}, {"planned_steps": []})
        == "needs planned steps"
    )
    assert (
        case_missing_input_reason("plan_adherence", {}, {"planned_steps": ["step 1"]})
        is None
    )


@pytest.mark.parametrize(
    "name",
    ["rag:contextual_relevancy", "rag:contextual_precision", "ragas"],
)
def test_case_missing_input_reason_retrieval_context(name):
    assert case_missing_input_reason(name, {}, {}) == "needs retrieval context"
    assert (
        case_missing_input_reason(name, {}, {"retrieval_context": ""})
        == "needs retrieval context"
    )
    assert (
        case_missing_input_reason(name, {}, {"retrieval_context": "doc chunk"})
        is None
    )


def test_case_missing_input_reason_contextual_recall_needs_both():
    assert (
        case_missing_input_reason("rag:contextual_recall", {}, {})
        == "needs retrieval context"
    )
    assert (
        case_missing_input_reason(
            "rag:contextual_recall", {}, {"expected_output": "answer"}
        )
        == "needs retrieval context"
    )
    assert (
        case_missing_input_reason(
            "rag:contextual_recall", {}, {"retrieval_context": "doc"}
        )
        == "needs expected output"
    )
    assert (
        case_missing_input_reason(
            "rag:contextual_recall",
            {},
            {"retrieval_context": "doc", "expected_output": "answer"},
        )
        is None
    )
    assert (
        case_missing_input_reason(
            "rag:contextual_recall",
            {"expected_output": "from cfg"},
            {"retrieval_context": "doc"},
        )
        is None
    )


def test_case_missing_input_reason_goal_accuracy():
    assert (
        case_missing_input_reason("content:goal_accuracy", {}, {})
        == "needs expected output"
    )
    assert (
        case_missing_input_reason(
            "content:goal_accuracy", {}, {"expected_output": "from case"}
        )
        is None
    )
    assert (
        case_missing_input_reason(
            "content:goal_accuracy", {"expected_output": "from cfg"}, {}
        )
        is None
    )


# ---- Runner.execute integration -----------------------------------------


@pytest.mark.asyncio
async def test_runner_forwards_expected_tools_and_args_to_judges():
    async def chat_agent(prompt: str, target: str) -> ChatResult:
        return ChatResult(
            text="found it",
            tool_calls=[ChatToolCall(name="search", args={"q": "eva", "limit": 5})],
        )

    llm = _stub_llm("0.95\nmatches")
    ds = Dataset(
        name="tool-expectations",
        target="http://fake/agent",
        evaluators=[
            {"name": "tool_correctness", "mode": "threshold", "min_score": 0.5},
            {"name": "argument_correctness", "mode": "threshold", "min_score": 0.5},
        ],
        tests=[
            EvaTestCase(
                id="t1",
                input="search eva",
                expected_tools=["search", "fetch"],
                expected_args={"search": {"q": "eva", "limit": 5}},
            )
        ],
    )

    run = await Runner(
        pm=make_manager(), call_agent=chat_agent, llm_adapter=llm
    ).execute(ds)

    assert llm.complete.await_count == 2
    assert run.skipped == []
    assert {(r.test_id, r.evaluator): r.score.value for r in run.results} == {
        ("t1", "tool_correctness"): 0.95,
        ("t1", "argument_correctness"): 0.95,
    }
    prompts = [call.args[0][0]["content"] for call in llm.complete.call_args_list]
    assert "['search', 'fetch']" in prompts[0]
    assert "{'search': {'q': 'eva', 'limit': 5}}" in prompts[1]


@pytest.mark.asyncio
async def test_runner_skips_contextual_recall_when_missing_and_scores_complete_case():
    llm = _stub_llm("0.88\ncovered")
    ds = Dataset(
        name="rag-mixed",
        target="http://fake/agent",
        evaluators=[
            {"name": "rag:contextual_recall", "mode": "threshold", "min_score": 0.5},
        ],
        tests=[
            EvaTestCase(
                id="no_ctx",
                input="q1",
                expected_output="expected 1",
            ),
            EvaTestCase(
                id="no_expected",
                input="q2",
                retrieval_context="retrieved doc 2",
            ),
            EvaTestCase(
                id="complete",
                input="q3",
                retrieval_context="retrieved doc 3",
                expected_output="expected 3",
            ),
        ],
    )

    run = await Runner(
        pm=make_manager(),
        call_agent=_plain_agent,
        llm_adapter=llm,
        concurrency="sequential",
    ).execute(ds)

    assert llm.complete.await_count == 1
    assert [(r.test_id, r.evaluator, r.score.value) for r in run.results] == [
        ("complete", "rag:contextual_recall", 0.88),
    ]
    assert "no_ctx (rag:contextual_recall): needs retrieval context" in run.skipped
    assert "no_expected (rag:contextual_recall): needs expected output" in run.skipped
    sent = llm.complete.call_args.args[0][0]["content"]
    assert "retrieved doc 3" in sent and "expected 3" in sent


@pytest.mark.asyncio
async def test_runner_skips_tool_correctness_on_empty_tool_events():
    llm = _stub_llm()
    ds = Dataset(
        name="no-tools",
        target="http://fake/agent",
        evaluators=[
            {"name": "tool_correctness", "mode": "threshold", "min_score": 0.5},
        ],
        tests=[EvaTestCase(id="t1", input="no tool calls here", expected_tools=["search"])],
    )

    run = await Runner(
        pm=make_manager(), call_agent=_plain_agent, llm_adapter=llm
    ).execute(ds)

    assert llm.complete.await_count == 0
    assert run.results == []
    assert "t1 (tool_correctness): needs tool events" in run.skipped


@pytest.mark.asyncio
async def test_runner_skips_plan_adherence_and_goal_accuracy_when_inputs_missing():
    llm = _stub_llm("0.9\ngood")
    ds = Dataset(
        name="plan-and-goal",
        target="http://fake/agent",
        evaluators=[
            {"name": "plan_adherence", "mode": "threshold", "min_score": 0.5},
            {"name": "content:goal_accuracy", "mode": "threshold", "min_score": 0.5},
        ],
        tests=[
            EvaTestCase(id="missing_both", input="q1"),
            EvaTestCase(
                id="has_both",
                input="q2",
                planned_steps=["step A", "step B"],
                expected_output="final answer",
            ),
        ],
    )

    run = await Runner(
        pm=make_manager(),
        call_agent=_plain_agent,
        llm_adapter=llm,
        concurrency="sequential",
    ).execute(ds)

    assert llm.complete.await_count == 2
    assert {(r.test_id, r.evaluator) for r in run.results} == {
        ("has_both", "plan_adherence"),
        ("has_both", "content:goal_accuracy"),
    }
    assert "missing_both (plan_adherence): needs planned steps" in run.skipped
    assert "missing_both (content:goal_accuracy): needs expected output" in run.skipped
