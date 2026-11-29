"""Shared judge helpers used by contract mode and the gateway."""
from __future__ import annotations

import pytest

from core.evaluators.builtin import BUILTIN_EVALUATOR_FACTORIES
from core.evaluators.judge_support import (
    JUDGE_MULTI_TURN,
    JUDGE_NEEDS,
    JUDGE_PER_TURN,
    JUDGE_PROMPT_ONLY,
    NO_JUDGE_REASON,
    build_judge,
    case_missing_input_reason,
    judge_skip_reason,
    missing_input_reason,
    run_judge,
)


class _Adapter:
    pass


def _err(name):
    try:
        BUILTIN_EVALUATOR_FACTORIES[name]({}, None)
    except ValueError as e:
        return e
    raise AssertionError(f"{name} is not a judge evaluator")


def test_classification_lives_in_core_and_cli_reexports_it():
    import cli.run_contract as rc

    assert rc.JUDGE_PROMPT_ONLY is JUDGE_PROMPT_ONLY
    assert rc.JUDGE_NEEDS is JUDGE_NEEDS


def test_no_adapter_wins_over_everything():
    assert (
        judge_skip_reason("tool_use", {}, _err("tool_use"), None, "the gateway")
        == NO_JUDGE_REASON
    )


def test_runnable_judge_has_no_skip_reason():
    assert judge_skip_reason("relevance", {}, _err("relevance"), _Adapter(), "x") is None


def test_needs_reason_names_the_runner():
    why = judge_skip_reason("ragas", {}, _err("ragas"), _Adapter(), "the gateway")
    assert why == (
        "needs retrieval context, which the gateway cannot supply (use dataset mode)"
    )
    why = judge_skip_reason("ragas", {}, _err("ragas"), _Adapter(), "a contract run")
    assert "which a contract run cannot supply" in why


def test_config_key_supplies_the_input():
    name = "content:goal_accuracy"
    assert "expected_output" in judge_skip_reason(
        name, {}, _err(name), _Adapter(), "the gateway"
    )
    assert judge_skip_reason(
        name, {"expected_output": "x"}, _err(name), _Adapter(), "the gateway"
    ) is None


def test_unclassified_judge_is_skipped_with_factory_error():
    err = ValueError("evaluator 'newjudge' requires an llm_adapter; none was provided")
    assert judge_skip_reason("newjudge", {}, err, _Adapter(), "x") == str(err)


def test_build_judge_reports_invalid_config():
    def factory(cfg, llm):
        return cfg["missing"]

    ev, why = build_judge(factory, {}, _Adapter())
    assert ev is None and why.startswith("invalid evaluator config (")


@pytest.mark.asyncio
async def test_run_judge_turns_failures_into_a_zero_score():
    class Boom:
        async def evaluate(self, prompt, response):
            raise RuntimeError("down\nmore")

    score = await run_judge(Boom(), "p", "r")
    assert score.value == 0.0 and score.reason == "judge error: RuntimeError: down"


@pytest.mark.asyncio
async def test_run_judge_passes_prompt_and_response():
    from core.models import Score

    class Ok:
        async def evaluate(self, prompt, response):
            return Score(value=1.0, reason=f"{prompt}|{response}")

    assert (await run_judge(Ok(), "P", "R")).reason == "P|R"


@pytest.mark.asyncio
async def test_run_judge_retries_transient_exception_and_succeeds():
    from core.models import Score

    class Flaky:
        def __init__(self):
            self.calls = 0

        async def evaluate(self, prompt, response):
            self.calls += 1
            if self.calls < 3:
                raise TimeoutError("transient timeout")
            return Score(value=0.85, reason="recovered")

    ev = Flaky()
    score = await run_judge(ev, "p", "r")
    assert ev.calls == 3
    assert score.value == pytest.approx(0.85)
    assert score.reason == "recovered"


@pytest.mark.asyncio
async def test_run_judge_exhausts_retries_on_exception():
    class AlwaysBoom:
        def __init__(self):
            self.calls = 0

        async def evaluate(self, prompt, response):
            self.calls += 1
            raise RuntimeError("still down\nsecond line")

    ev = AlwaysBoom()
    score = await run_judge(ev, "p", "r")
    assert ev.calls == 3
    assert score.value == 0.0
    assert score.reason == "judge error: RuntimeError: still down"


@pytest.mark.asyncio
async def test_run_judge_retries_parse_error_and_succeeds():
    from core.models import Score

    class FlakyParse:
        def __init__(self):
            self.calls = 0

        async def evaluate(self, prompt, response):
            self.calls += 1
            if self.calls == 1:
                return Score(
                    value=0.0,
                    reason="judge parse error: garbage",
                    metadata={"evaluator_id": "relevance", "parse_error": True},
                )
            return Score(
                value=0.9,
                reason="valid json",
                metadata={"evaluator_id": "relevance", "applicable": True},
            )

    ev = FlakyParse()
    score = await run_judge(ev, "p", "r")
    assert ev.calls == 2
    assert score.value == pytest.approx(0.9)
    assert score.reason == "valid json"


@pytest.mark.asyncio
async def test_run_judge_exhausts_retries_on_parse_error():
    from core.models import Score

    class AlwaysBadParse:
        def __init__(self):
            self.calls = 0

        async def evaluate(self, prompt, response):
            self.calls += 1
            return Score(
                value=0.0,
                reason="judge parse error: nope",
                metadata={"evaluator_id": "relevance", "parse_error": True},
            )

    ev = AlwaysBadParse()
    score = await run_judge(ev, "p", "r")
    assert ev.calls == 3
    assert score.value == 0.0
    assert score.reason == "judge parse error: nope"
    assert score.metadata.get("parse_error") is True


@pytest.mark.asyncio
async def test_run_judge_never_retries_valid_low_score_or_na():
    from core.models import Score

    class ValidLow:
        def __init__(self):
            self.calls = 0

        async def evaluate(self, prompt, response):
            self.calls += 1
            return Score(value=0.0, reason="legitimately wrong", metadata={"applicable": True})

    low = ValidLow()
    score = await run_judge(low, "p", "r")
    assert low.calls == 1
    assert score.value == 0.0

    class ValidNA:
        def __init__(self):
            self.calls = 0

        async def evaluate(self, prompt, response):
            self.calls += 1
            return Score(value=1.0, reason="not applicable", metadata={"applicable": False})

    na = ValidNA()
    na_score = await run_judge(na, "p", "r")
    assert na.calls == 1
    assert na_score.metadata["applicable"] is False


@pytest.mark.asyncio
async def test_run_judge_respects_custom_max_retries():
    class Boom:
        def __init__(self):
            self.calls = 0

        async def evaluate(self, prompt, response):
            self.calls += 1
            raise RuntimeError("boom")

    ev = Boom()
    score = await run_judge(ev, "p", "r", max_retries=0)
    assert ev.calls == 1
    assert score.value == 0.0
    assert score.reason == "judge error: RuntimeError: boom"


def test_multi_turn_sets_and_skip_reasons():
    expected = frozenset({
        "knowledge_retention",
        "conversation_completeness",
        "turn_relevancy",
        "turn_faithfulness",
        "role_adherence",
    })
    assert JUDGE_MULTI_TURN == expected
    assert JUDGE_PER_TURN == frozenset({"turn_relevancy", "turn_faithfulness"})
    for name in expected:
        assert JUDGE_NEEDS[name] == ("conversation history", None)
        assert name not in JUDGE_PROMPT_ONLY
        why = judge_skip_reason(name, {}, _err(name), _Adapter(), "the gateway")
        assert why is not None and "needs conversation history" in why
        assert "needs conversation history" in (
            missing_input_reason(name, {}, "a contract run") or ""
        )
        assert case_missing_input_reason(name, {}, {}) == "needs conversation history"
        assert (
            case_missing_input_reason(
                name, {}, {"conversation_history": [{"role": "user", "content": "hi"}]}
            )
            is None
        )
        assert missing_input_reason(name, {}, "the gateway", has_history=True) is None
        assert (
            judge_skip_reason(
                name, {}, _err(name), _Adapter(), "the gateway", has_history=True
            )
            is None
        )
        assert (
            judge_skip_reason(name, {}, _err(name), None, "the gateway", has_history=True)
            == NO_JUDGE_REASON
        )
    assert (
        judge_skip_reason(
            "ragas", {}, _err("ragas"), _Adapter(), "the gateway", has_history=True
        )
        is not None
    )
