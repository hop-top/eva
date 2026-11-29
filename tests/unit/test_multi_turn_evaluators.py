# tests/unit/test_multi_turn_evaluators.py
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli.run_contract import evaluate_contract
from core.dataset import Dataset, EvaTestCase
from core.evaluators import EVALUATOR_REGISTRY
from core.evaluators.builtin import BUILTIN_EVALUATOR_FACTORIES
from core.evaluators.errors import EvaluatorConfigError, JudgeAdapterRequired, build_evaluator
from core.evaluators.judge_support import (
    JUDGE_MULTI_TURN,
    JUDGE_NEEDS,
    JUDGE_PER_TURN,
    case_missing_input_reason,
    missing_input_reason,
)
from core.evaluators.llm_judge import (
    KnowledgeRetentionEvaluator,
    ConversationCompletenessEvaluator,
    TurnRelevancyEvaluator,
    TurnFaithfulnessEvaluator,
    RoleAdherenceEvaluator,
)
from core.models import Score
from core.plugins import make_manager
from core.runner import Runner


def make_mock_llm(reply: str) -> AsyncMock:
    mock = AsyncMock()
    completion = MagicMock()
    completion.content = reply
    mock.complete = AsyncMock(return_value=completion)
    return mock


HISTORY = [
    {"role": "user", "content": "My name is Alice and I live in Paris."},
    {"role": "assistant", "content": "Nice to meet you, Alice!"},
    {"role": "user", "content": "What city do I live in?"},
]


# ---------------------------------------------------------------------------
# KnowledgeRetentionEvaluator (T-0180)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_knowledge_retention_high_score():
    llm = make_mock_llm("0.95\nAgent correctly recalled that the user lives in Paris.")
    ev = KnowledgeRetentionEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="What city do I live in?",
        response="You live in Paris.",
        conversation_history=HISTORY,
    )
    assert isinstance(score, Score)
    assert score.value == pytest.approx(0.95)
    assert score.metadata["evaluator_id"] == "knowledge_retention"
    content = llm.complete.call_args[0][0][0]["content"]
    assert "Paris" in content


@pytest.mark.asyncio
async def test_knowledge_retention_low_score():
    llm = make_mock_llm("0.1\nAgent contradicted earlier information by saying London.")
    ev = KnowledgeRetentionEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="What city do I live in?",
        response="You live in London.",
        conversation_history=HISTORY,
    )
    assert score.value == pytest.approx(0.1)
    assert "contradicted" in score.reason


# ---------------------------------------------------------------------------
# ConversationCompletenessEvaluator (T-0181)
# ---------------------------------------------------------------------------

COMPLETENESS_HISTORY = [
    {"role": "user", "content": "What is the capital of France? Also, what is 2+2?"},
    {"role": "assistant", "content": "The capital of France is Paris."},
]


@pytest.mark.asyncio
async def test_conversation_completeness_high_score():
    llm = make_mock_llm("0.9\nBoth user requests were addressed.")
    ev = ConversationCompletenessEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="What is 2+2?",
        response="The capital of France is Paris. Also, 2+2 equals 4.",
        conversation_history=COMPLETENESS_HISTORY,
    )
    assert score.value == pytest.approx(0.9)
    assert score.metadata["evaluator_id"] == "conversation_completeness"


@pytest.mark.asyncio
async def test_conversation_completeness_low_score():
    llm = make_mock_llm("0.3\nOnly one of the two user requests was answered.")
    ev = ConversationCompletenessEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="What is 2+2?",
        response="The capital of France is Paris.",
        conversation_history=COMPLETENESS_HISTORY,
    )
    assert score.value == pytest.approx(0.3)


# ---------------------------------------------------------------------------
# TurnRelevancyEvaluator (T-0182)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_turn_relevancy_high_score():
    llm = make_mock_llm("0.92\nResponse directly addresses the question about Python.")
    ev = TurnRelevancyEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="What is Python?",
        response="Python is a high-level programming language.",
    )
    assert score.value == pytest.approx(0.92)
    assert score.metadata["evaluator_id"] == "turn_relevancy"
    content = llm.complete.call_args[0][0][0]["content"]
    assert "What is Python?" in content


@pytest.mark.asyncio
async def test_turn_relevancy_low_score():
    llm = make_mock_llm("0.05\nResponse is completely off-topic.")
    ev = TurnRelevancyEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="What is Python?",
        response="The weather today is sunny.",
    )
    assert score.value == pytest.approx(0.05)


# ---------------------------------------------------------------------------
# TurnFaithfulnessEvaluator (T-0183)
# ---------------------------------------------------------------------------

FAITH_HISTORY = [
    {"role": "user", "content": "Tell me about the Eiffel Tower."},
    {"role": "assistant", "content": "The Eiffel Tower is in Paris, built in 1889."},
]


@pytest.mark.asyncio
async def test_turn_faithfulness_high_score():
    llm = make_mock_llm("0.88\nClaims are consistent with the retrieved context.")
    ev = TurnFaithfulnessEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="How tall is it?",
        response="The Eiffel Tower is 330 metres tall.",
        conversation_history=FAITH_HISTORY,
        retrieval_context="The Eiffel Tower stands 330 metres (1,083 ft) tall.",
    )
    assert score.value == pytest.approx(0.88)
    assert score.metadata["evaluator_id"] == "turn_faithfulness"
    content = llm.complete.call_args[0][0][0]["content"]
    assert "330 metres" in content


@pytest.mark.asyncio
async def test_turn_faithfulness_low_score():
    llm = make_mock_llm("0.15\nResponse contradicts retrieved context about the height.")
    ev = TurnFaithfulnessEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="How tall is it?",
        response="The Eiffel Tower is 500 metres tall.",
        conversation_history=FAITH_HISTORY,
        retrieval_context="The Eiffel Tower stands 330 metres (1,083 ft) tall.",
    )
    assert score.value == pytest.approx(0.15)


# ---------------------------------------------------------------------------
# RoleAdherenceEvaluator (T-0184)
# ---------------------------------------------------------------------------

ROLE_HISTORY = [
    {"role": "user", "content": "Hello!"},
    {"role": "assistant", "content": "Ahoy, matey! What can I help ye with?"},
    {"role": "user", "content": "What is the weather?"},
]


@pytest.mark.asyncio
async def test_role_adherence_default_persona():
    llm = make_mock_llm("0.85\nAssistant maintained a helpful tone throughout.")
    ev = RoleAdherenceEvaluator(llm_adapter=llm)
    assert ev.persona == "assistant"
    score = await ev.evaluate(
        prompt="What is the weather?",
        response="I can help with that!",
        conversation_history=ROLE_HISTORY,
    )
    assert score.value == pytest.approx(0.85)
    assert score.metadata["evaluator_id"] == "role_adherence"
    content = llm.complete.call_args[0][0][0]["content"]
    assert "'assistant'" in content


@pytest.mark.asyncio
async def test_role_adherence_custom_persona():
    llm = make_mock_llm("0.95\nPirate persona maintained consistently.")
    ev = RoleAdherenceEvaluator(llm_adapter=llm, persona="pirate")
    assert ev.persona == "pirate"
    score = await ev.evaluate(
        prompt="What is the weather?",
        response="Arrr, the seas be calm today, matey!",
        conversation_history=ROLE_HISTORY,
    )
    assert score.value == pytest.approx(0.95)
    content = llm.complete.call_args[0][0][0]["content"]
    assert "'pirate'" in content


# ---------------------------------------------------------------------------
# Built-in registry, config validation, prompt context, and skip gating
# ---------------------------------------------------------------------------

MULTI_TURN_CLASSES = {
    "knowledge_retention": KnowledgeRetentionEvaluator,
    "conversation_completeness": ConversationCompletenessEvaluator,
    "turn_relevancy": TurnRelevancyEvaluator,
    "turn_faithfulness": TurnFaithfulnessEvaluator,
    "role_adherence": RoleAdherenceEvaluator,
}


@pytest.mark.parametrize("name,cls", list(MULTI_TURN_CLASSES.items()))
def test_multi_turn_registered_in_builtin_and_registry(name, cls):
    assert name in BUILTIN_EVALUATOR_FACTORIES
    assert EVALUATOR_REGISTRY.get(name) is cls

    llm = make_mock_llm("1.0")
    ev = BUILTIN_EVALUATOR_FACTORIES[name]({}, llm)
    assert isinstance(ev, cls)

    with pytest.raises(JudgeAdapterRequired):
        BUILTIN_EVALUATOR_FACTORIES[name]({}, None)


def test_role_adherence_persona_config_and_validation():
    llm = make_mock_llm("1.0")
    factory = BUILTIN_EVALUATOR_FACTORIES["role_adherence"]

    default_ev = factory({}, llm)
    assert isinstance(default_ev, RoleAdherenceEvaluator)
    assert default_ev.persona == "assistant"

    custom_ev = factory({"persona": "pirate"}, llm)
    assert custom_ev.persona == "pirate"

    for bad_persona in (123, None, ["pirate"], True):
        with pytest.raises(EvaluatorConfigError, match="persona"):
            factory({"persona": bad_persona}, llm)
        with pytest.raises(EvaluatorConfigError, match="persona"):
            build_evaluator("role_adherence", factory, {"persona": bad_persona}, None)


@pytest.mark.asyncio
async def test_turn_relevancy_includes_conversation_history_when_provided():
    llm = make_mock_llm("0.9\nRelevant to prior context.")
    ev = TurnRelevancyEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="And what about its capital?",
        response="The capital of France is Paris.",
        conversation_history=HISTORY,
    )
    assert score.value == pytest.approx(0.9)
    content = llm.complete.call_args[0][0][0]["content"]
    assert "Conversation history:" in content
    assert "My name is Alice and I live in Paris." in content


@pytest.mark.asyncio
async def test_turn_faithfulness_runs_without_retrieval_context():
    llm = make_mock_llm('{"reasoning": "grounded in history", "applicable": true, "score": 0.91}')
    ev = TurnFaithfulnessEvaluator(llm_adapter=llm)
    score = await ev.evaluate(
        prompt="When was it built?",
        response="It was built in 1889.",
        conversation_history=FAITH_HISTORY,
    )
    assert score.value == pytest.approx(0.91)
    content = llm.complete.call_args[0][0][0]["content"]
    assert "built in 1889" in content
    assert "Retrieval context:" not in content

    score_none = await ev.evaluate(
        prompt="When was it built?",
        response="It was built in 1889.",
        conversation_history=FAITH_HISTORY,
        retrieval_context=None,
    )
    assert score_none.value == pytest.approx(0.91)
    content_none = llm.complete.call_args[0][0][0]["content"]
    assert "Retrieval context:" not in content_none


def test_judge_multi_turn_constants_and_needs():
    assert JUDGE_MULTI_TURN == frozenset(MULTI_TURN_CLASSES)
    assert JUDGE_PER_TURN == frozenset({"turn_relevancy", "turn_faithfulness"})
    assert JUDGE_PER_TURN < JUDGE_MULTI_TURN
    for name in MULTI_TURN_CLASSES:
        assert JUDGE_NEEDS[name] == ("conversation history", None)
        reason = missing_input_reason(name, {}, "the gateway")
        assert reason is not None and "needs conversation history" in reason


@pytest.mark.parametrize("name", list(MULTI_TURN_CLASSES))
def test_case_missing_input_reason_gates_on_conversation_history(name):
    assert case_missing_input_reason(name, {}, {}) == "needs conversation history"
    assert (
        case_missing_input_reason(name, {}, {"conversation_history": []})
        == "needs conversation history"
    )
    assert (
        case_missing_input_reason(name, {}, {"conversation_history": None})
        == "needs conversation history"
    )
    assert (
        case_missing_input_reason(name, {}, {"conversation_history": HISTORY})
        is None
    )


@pytest.mark.parametrize("name", list(MULTI_TURN_CLASSES))
def test_evaluate_contract_skips_multi_turn_judges_with_zero_llm_calls(tmp_path: Path, name: str):
    contract = tmp_path / f"{name}.yaml"
    contract.write_text(
        f"name: c-{name}\nprovider: noop\nevaluators:\n  - name: {name}\n"
    )
    llm = make_mock_llm("1.0")
    with patch("litellm.acompletion", new_callable=AsyncMock) as acompletion:
        report = evaluate_contract(
            contract,
            "Sample response",
            llm_adapter=llm,
            prompt="Sample prompt",
        )
    llm.complete.assert_not_awaited()
    acompletion.assert_not_awaited()
    assert report.outcomes == []
    assert len(report.skipped_judge) == 1
    assert report.skipped_judge[0].startswith(f"{name}: ")
    assert "needs conversation history" in report.skipped_judge[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(MULTI_TURN_CLASSES))
async def test_single_turn_runner_execute_skips_multi_turn_judges(name: str):
    llm = make_mock_llm("1.0")

    async def fake_agent(prompt: str, target: str) -> str:
        return "Hello from agent"

    ds = Dataset(
        name="single-turn-ds",
        target="http://fake/agent",
        evaluators=[{"name": name, "mode": "threshold", "min_score": 0.5}],
        tests=[EvaTestCase(id="t1", input="Hi there")],
    )
    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=llm)
    run = await runner.execute(ds)

    llm.complete.assert_not_awaited()
    assert run.results == []
    assert any(
        f"t1 ({name}): needs conversation history" == entry for entry in run.skipped
    )
