"""Unit tests for CriteriaJudgeEvaluator (batched multi-criterion LLM judge)."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

import core.evaluators as evaluators_pkg
import core.evaluators.llm_judge as llm_judge_mod
from core.evaluators import CriteriaJudgeEvaluator, EVALUATOR_REGISTRY
from core.evaluators.builtin import BUILTIN_EVALUATOR_FACTORIES
from core.evaluators.errors import (
    EvaluatorConfigError,
    JudgeAdapterRequired,
    build_evaluator,
)
from core.evaluators.judge_support import (
    JUDGE_NEEDS,
    JUDGE_PROMPT_ONLY,
    build_judge,
    case_missing_input_reason,
    judge_skip_reason,
    missing_input_reason,
    run_judge,
)
from core.models import Score


def _mock_llm(*replies: str) -> AsyncMock:
    mock = AsyncMock()
    completions = []
    for reply in replies:
        comp = MagicMock()
        comp.content = reply
        completions.append(comp)
    mock.complete = AsyncMock(side_effect=completions)
    return mock


THREE_CRITERIA = [
    {"id": "accuracy", "criterion": "Response is factually accurate", "required": True},
    {"id": "tone", "criterion": "Response uses a polite tone", "required": False},
    {"id": "concise", "criterion": "Response is concise", "required": False, "min_score": 0.7},
]


# ---------------------------------------------------------------------------
# Batched single-call evaluation & breakdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_batched_call_grades_three_criteria():
    payload = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "All facts match.", "applicable": True, "score": 0.9},
                {"id": "tone", "reasoning": "Polite phrasing.", "applicable": True, "score": 0.8},
                {"id": "concise", "reasoning": "Brief and clear.", "applicable": True, "score": 0.75},
            ]
        }
    )
    llm = _mock_llm(payload)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    score = await ev.evaluate(
        prompt="What is the capital of France?",
        response="Paris is the capital of France.",
    )

    assert llm.complete.await_count == 1
    assert isinstance(score, Score)
    assert score.value == pytest.approx(1.0)
    assert score.reason is None
    assert score.metadata["evaluator_id"] == "criteria_judge"
    assert score.metadata["applicable"] is True

    breakdown = score.metadata["criteria"]
    assert [c["id"] for c in breakdown] == ["accuracy", "tone", "concise"]
    assert breakdown[0] == {
        "id": "accuracy",
        "applicable": True,
        "score": pytest.approx(0.9),
        "passed": True,
        "required": True,
        "reasoning": "All facts match.",
    }
    assert breakdown[1]["passed"] is True
    assert breakdown[1]["required"] is False
    assert breakdown[2]["passed"] is True


@pytest.mark.asyncio
async def test_batched_prompt_includes_optional_context_and_handles_fenced_json():
    fenced = (
        "```json\n"
        + json.dumps(
            {
                "verdicts": [
                    {"id": "c1", "reasoning": "Grounded.", "applicable": True, "score": 1.4},
                ]
            }
        )
        + "\n```"
    )
    llm = _mock_llm(fenced)
    ev = CriteriaJudgeEvaluator(
        llm_adapter=llm,
        criteria=[{"id": "c1", "criterion": "Matches retrieval context"}],
    )

    score = await ev.evaluate(
        prompt="Summarize",
        response="Paris.",
        retrieval_context="CTX-SNIPPET-99",
        expected_output="EXPECTED-OUT-88",
        conversation_history=[{"role": "user", "content": "HIST-MSG-77"}],
    )

    assert llm.complete.await_count == 1
    sent_prompt = llm.complete.await_args.args[0][0]["content"]
    assert "CTX-SNIPPET-99" in sent_prompt
    assert "EXPECTED-OUT-88" in sent_prompt
    assert "HIST-MSG-77" in sent_prompt
    assert score.value == pytest.approx(1.0)
    assert score.metadata["criteria"][0]["score"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Partial response fallback retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_response_retries_missing_id_once_and_succeeds():
    partial_batch = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "Correct.", "applicable": True, "score": 0.9},
                {"id": "tone", "reasoning": "Polite.", "applicable": True, "score": 0.8},
            ]
        }
    )
    single_fallback = json.dumps(
        {"reasoning": "Short enough.", "applicable": True, "score": 0.85}
    )
    llm = _mock_llm(partial_batch, single_fallback)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    score = await ev.evaluate(prompt="q", response="r")

    assert llm.complete.await_count == 2
    fallback_prompt = llm.complete.await_args_list[1].args[0][0]["content"]
    assert "concise" in fallback_prompt or "Response is concise" in fallback_prompt
    assert score.value == pytest.approx(1.0)
    assert score.reason is None
    by_id = {c["id"]: c for c in score.metadata["criteria"]}
    assert by_id["concise"]["score"] == pytest.approx(0.85)
    assert by_id["concise"]["passed"] is True
    assert by_id["concise"]["reasoning"] == "Short enough."


@pytest.mark.asyncio
async def test_missing_required_id_after_fallback_retry_scores_zero():
    partial_batch = json.dumps(
        {
            "verdicts": [
                {"id": "tone", "reasoning": "Polite.", "applicable": True, "score": 0.9},
                {"id": "concise", "reasoning": "Short.", "applicable": True, "score": 0.9},
            ]
        }
    )
    llm = _mock_llm(partial_batch, "still garbage output")
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    score = await ev.evaluate(prompt="q", response="r")

    assert llm.complete.await_count == 2
    assert score.value == pytest.approx(0.0)
    assert score.metadata["applicable"] is True
    assert "accuracy" in (score.reason or "")
    by_id = {c["id"]: c for c in score.metadata["criteria"]}
    assert by_id["accuracy"] == {
        "id": "accuracy",
        "applicable": True,
        "score": 0.0,
        "passed": False,
        "required": True,
        "reasoning": "missing verdict from judge",
    }


# ---------------------------------------------------------------------------
# N/A handling, required failure, and optional fractional scoring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_not_applicable_criterion_excluded_from_denominator():
    payload = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "No factual claim.", "applicable": False, "score": 0.0},
                {"id": "tone", "reasoning": "Polite.", "applicable": True, "score": 0.9},
                {"id": "concise", "reasoning": "Too verbose.", "applicable": True, "score": 0.2},
            ]
        }
    )
    llm = _mock_llm(payload)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    score = await ev.evaluate(prompt="q", response="r")

    assert llm.complete.await_count == 1
    assert score.value == pytest.approx(0.5)
    assert score.metadata["applicable"] is True
    by_id = {c["id"]: c for c in score.metadata["criteria"]}
    assert by_id["accuracy"]["applicable"] is False
    assert by_id["accuracy"]["passed"] is True
    assert by_id["tone"]["passed"] is True
    assert by_id["concise"]["passed"] is False


@pytest.mark.asyncio
async def test_all_criteria_not_applicable_returns_one_and_applicable_false():
    payload = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "N/A", "applicable": False, "score": 0.0},
                {"id": "tone", "reasoning": "N/A", "applicable": False, "score": 0.0},
                {"id": "concise", "reasoning": "N/A", "applicable": False, "score": 0.0},
            ]
        }
    )
    llm = _mock_llm(payload)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    score = await ev.evaluate(prompt="q", response="r")

    assert score.value == pytest.approx(1.0)
    assert score.reason == "all criteria not applicable"
    assert score.metadata["evaluator_id"] == "criteria_judge"
    assert score.metadata["applicable"] is False
    assert len(score.metadata["criteria"]) == 3
    assert all(c["applicable"] is False and c["passed"] is True for c in score.metadata["criteria"])


@pytest.mark.asyncio
async def test_failed_required_criterion_scores_zero_even_when_others_pass():
    payload = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "Wrong capital.", "applicable": True, "score": 0.1},
                {"id": "tone", "reasoning": "Very polite.", "applicable": True, "score": 1.0},
                {"id": "concise", "reasoning": "Very short.", "applicable": True, "score": 1.0},
            ]
        }
    )
    llm = _mock_llm(payload)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    score = await ev.evaluate(prompt="q", response="r")

    assert score.value == pytest.approx(0.0)
    assert score.metadata["applicable"] is True
    assert "accuracy" in (score.reason or "")
    assert "Wrong capital." in (score.reason or "")


@pytest.mark.asyncio
async def test_failed_optional_criterion_returns_fractional_score():
    payload = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "Accurate.", "applicable": True, "score": 0.9},
                {"id": "tone", "reasoning": "Friendly.", "applicable": True, "score": 0.8},
                {"id": "concise", "reasoning": "Wordy.", "applicable": True, "score": 0.65},
            ]
        }
    )
    llm = _mock_llm(payload)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    score = await ev.evaluate(prompt="q", response="r")

    assert score.value == pytest.approx(2 / 3)
    assert score.metadata["applicable"] is True
    assert "concise" in (score.reason or "")
    assert "Wordy." in (score.reason or "")


# ---------------------------------------------------------------------------
# Malformed JSON -> parse_error=True & run_judge retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_json_sets_parse_error_and_run_judge_retries():
    good_payload = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "Good.", "applicable": True, "score": 0.9},
                {"id": "tone", "reasoning": "Good.", "applicable": True, "score": 0.8},
                {"id": "concise", "reasoning": "Good.", "applicable": True, "score": 0.9},
            ]
        }
    )
    llm_bad = _mock_llm("not json at all")
    ev_bad = CriteriaJudgeEvaluator(llm_adapter=llm_bad, criteria=THREE_CRITERIA)
    bad_score = await ev_bad.evaluate(prompt="q", response="r")
    assert bad_score.value == pytest.approx(0.0)
    assert bad_score.reason.startswith("judge parse error:")
    assert bad_score.metadata["evaluator_id"] == "criteria_judge"
    assert bad_score.metadata["parse_error"] is True

    llm_retry = _mock_llm("completely broken output", good_payload)
    ev_retry = CriteriaJudgeEvaluator(llm_adapter=llm_retry, criteria=THREE_CRITERIA)
    recovered = await run_judge(ev_retry, "q", "r")
    assert llm_retry.complete.await_count == 2
    assert recovered.value == pytest.approx(1.0)
    assert recovered.metadata.get("parse_error") is not True


# ---------------------------------------------------------------------------
# Config validation & factory/registry wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_criteria",
    [
        [],
        "not-a-list",
        ["not-a-dict"],
        [{"criterion": "missing id"}],
        [{"id": "", "criterion": "empty id"}],
        [{"id": "   ", "criterion": "blank id"}],
        [{"id": 123, "criterion": "non-str id"}],
        [{"id": "a"}],
        [{"id": "a", "criterion": ""}],
        [{"id": "a", "criterion": "   "}],
        [{"id": "a", "criterion": 42}],
        [{"id": "a", "criterion": "first"}, {"id": "a", "criterion": "duplicate"}],
        [{"id": "a", "criterion": "ok", "required": "yes"}],
        [{"id": "a", "criterion": "ok", "min_score": 1.5}],
        [{"id": "a", "criterion": "ok", "min_score": -0.1}],
        [{"id": "a", "criterion": "ok", "min_score": True}],
        [{"id": "a", "criterion": "ok", "min_score": "0.5"}],
    ],
)
def test_invalid_criteria_raises_value_error_and_config_error(bad_criteria):
    adapter = _mock_llm()
    with pytest.raises(ValueError):
        CriteriaJudgeEvaluator(llm_adapter=adapter, criteria=bad_criteria)

    with pytest.raises(EvaluatorConfigError) as exc:
        build_evaluator(
            "criteria_judge",
            BUILTIN_EVALUATOR_FACTORIES["criteria_judge"],
            {"criteria": bad_criteria},
            adapter,
        )
    assert exc.value.evaluator == "criteria_judge"

    ev, why = build_judge(
        BUILTIN_EVALUATOR_FACTORIES["criteria_judge"],
        {"criteria": bad_criteria},
        adapter,
    )
    assert ev is None
    assert why is not None and why.startswith("invalid evaluator config (")


def test_invalid_default_min_score_raises_value_error():
    adapter = _mock_llm()
    for bad in (-0.1, 1.1, True, "0.5", float("nan")):
        with pytest.raises(ValueError):
            CriteriaJudgeEvaluator(
                llm_adapter=adapter,
                criteria=[{"id": "a", "criterion": "ok"}],
                default_min_score=bad,
            )


def test_builtin_factory_registry_and_judge_support_registration():
    assert "criteria_judge" in BUILTIN_EVALUATOR_FACTORIES
    assert "criteria_judge" not in JUDGE_PROMPT_ONLY
    assert JUDGE_NEEDS["criteria_judge"] == ("criteria", "criteria")
    assert EVALUATOR_REGISTRY["criteria_judge"] is CriteriaJudgeEvaluator
    assert "CriteriaJudgeEvaluator" in llm_judge_mod.__all__
    assert "CriteriaJudgeEvaluator" in evaluators_pkg.__all__

    factory = BUILTIN_EVALUATOR_FACTORIES["criteria_judge"]

    with pytest.raises(JudgeAdapterRequired):
        factory({}, None)

    with pytest.raises(JudgeAdapterRequired):
        factory({"criteria": "c"}, None)

    adapter = _mock_llm()
    ev_no_static = build_evaluator("criteria_judge", factory, {}, adapter)
    assert isinstance(ev_no_static, CriteriaJudgeEvaluator)
    assert ev_no_static.criteria == []

    ev = build_evaluator(
        "criteria_judge",
        factory,
        {"criteria": THREE_CRITERIA, "default_min_score": 0.6},
        adapter,
    )
    assert isinstance(ev, CriteriaJudgeEvaluator)
    assert ev.evaluator_id == "criteria_judge"

    try:
        factory({}, None)
    except ValueError as err:
        why_missing = judge_skip_reason("criteria_judge", {}, err, adapter, "the gateway")
        assert why_missing == "needs criteria: set `criteria` in the contract, or use dataset mode"
        assert (
            judge_skip_reason(
                "criteria_judge", {"criteria": THREE_CRITERIA}, err, adapter, "the gateway"
            )
            is None
        )
        assert judge_skip_reason("criteria_judge", {}, err, None, "the gateway") is not None


@pytest.mark.asyncio
async def test_dataset_runner_executes_criteria_judge():
    from core.dataset import Dataset, EvaTestCase
    from core.plugins import make_manager
    from core.runner import Runner

    payload = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "Accurate.", "applicable": True, "score": 0.9},
                {"id": "tone", "reasoning": "Polite.", "applicable": True, "score": 0.8},
                {"id": "concise", "reasoning": "Too long.", "applicable": True, "score": 0.3},
            ]
        }
    )
    adapter = _mock_llm(payload)

    async def fake_agent(prompt: str, target: str) -> str:
        return "Paris is the capital of France, located in Europe."

    ds = Dataset(
        name="criteria-ds",
        target="http://fake/agent",
        evaluators=[
            {
                "name": "criteria_judge",
                "criteria": THREE_CRITERIA,
                "mode": "threshold",
                "min_score": 0.6,
            }
        ],
        tests=[EvaTestCase(id="t1", input="Capital of France?")],
    )
    run = await Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=adapter).execute(ds)

    assert adapter.complete.await_count == 1
    assert len(run.results) == 1
    res = run.results[0]
    assert res.evaluator == "criteria_judge"
    assert res.score.value == pytest.approx(2 / 3)
    assert res.passed is True
    assert len(res.score.metadata["criteria"]) == 3


def test_contract_mode_executes_criteria_judge(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch

    import yaml

    from cli.run_contract import evaluate_contract
    from core.llm import LiteLLMAdapter

    contract_path = tmp_path / "criteria.yaml"
    contract_path.write_text(
        yaml.safe_dump(
            {
                "name": "criteria-contract",
                "provider": "noop",
                "evaluators": [
                    {
                        "name": "criteria_judge",
                        "mode": "threshold",
                        "min_score": 0.5,
                        "criteria": THREE_CRITERIA,
                    }
                ],
            }
        )
    )
    reply = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "Right.", "applicable": True, "score": 0.9},
                {"id": "tone", "reasoning": "Polite.", "applicable": True, "score": 0.8},
                {"id": "concise", "reasoning": "Short.", "applicable": True, "score": 0.9},
            ]
        }
    )
    resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=reply))],
        usage=None,
        model="m",
    )
    with patch("litellm.acompletion", new_callable=AsyncMock, return_value=resp) as m:
        report = evaluate_contract(
            contract_path,
            "Paris.",
            llm_adapter=LiteLLMAdapter("openai/judge-model"),
            prompt="Capital of France?",
        )

    assert m.await_count == 1
    assert report.passed is True
    assert report.skipped_judge == []
    assert len(report.outcomes) == 1
    assert report.outcomes[0].name == "criteria_judge"
    assert report.outcomes[0].score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Per-case criteria (metadata.criteria / context criteria) & gating
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_case_criteria_via_context_and_metadata_without_static():
    c1 = [{"id": "mentions_paris", "criterion": "Mentions Paris", "required": True}]
    c2 = [{"id": "mentions_rome", "criterion": "Mentions Rome", "required": True}]
    reply1 = json.dumps(
        {"verdicts": [{"id": "mentions_paris", "reasoning": "Yes.", "applicable": True, "score": 0.95}]}
    )
    reply2 = json.dumps(
        {"verdicts": [{"id": "mentions_rome", "reasoning": "Yes.", "applicable": True, "score": 0.85}]}
    )
    llm = _mock_llm(reply1, reply2)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm)
    assert ev.criteria == []

    score1 = await ev.evaluate(prompt="Capital of France?", response="Paris.", criteria=c1)
    assert score1.value == pytest.approx(1.0)
    assert [c["id"] for c in score1.metadata["criteria"]] == ["mentions_paris"]
    assert "Mentions Paris" in llm.complete.await_args_list[0].args[0][0]["content"]

    score2 = await ev.evaluate(
        prompt="Capital of Italy?", response="Rome.", metadata={"criteria": c2}
    )
    assert score2.value == pytest.approx(1.0)
    assert [c["id"] for c in score2.metadata["criteria"]] == ["mentions_rome"]
    assert "Mentions Rome" in llm.complete.await_args_list[1].args[0][0]["content"]
    assert ev.criteria == []

    with pytest.raises(ValueError, match="criteria"):
        await ev.evaluate(prompt="q", response="r")

    with pytest.raises(ValueError):
        await ev.evaluate(prompt="q", response="r", metadata={"criteria": []})


@pytest.mark.asyncio
async def test_per_case_criteria_overrides_static_criteria():
    override = [{"id": "tokyo", "criterion": "Mentions Tokyo", "required": True}]
    reply_override = json.dumps(
        {"verdicts": [{"id": "tokyo", "reasoning": "Mentions Tokyo.", "applicable": True, "score": 0.9}]}
    )
    reply_static = json.dumps(
        {
            "verdicts": [
                {"id": "accuracy", "reasoning": "Accurate.", "applicable": True, "score": 0.9},
                {"id": "tone", "reasoning": "Polite.", "applicable": True, "score": 0.9},
                {"id": "concise", "reasoning": "Brief.", "applicable": True, "score": 0.9},
            ]
        }
    )
    llm = _mock_llm(reply_override, reply_static)
    ev = CriteriaJudgeEvaluator(llm_adapter=llm, criteria=THREE_CRITERIA)

    s_override = await ev.evaluate(
        prompt="Capital of Japan?",
        response="Tokyo.",
        metadata={"criteria": override},
    )
    assert [c["id"] for c in s_override.metadata["criteria"]] == ["tokyo"]
    prompt_override = llm.complete.await_args_list[0].args[0][0]["content"]
    assert "Mentions Tokyo" in prompt_override
    assert "accuracy" not in prompt_override

    s_static = await ev.evaluate(prompt="Capital of France?", response="Paris.")
    assert [c["id"] for c in s_static.metadata["criteria"]] == ["accuracy", "tone", "concise"]


def test_case_missing_input_reason_and_missing_input_reason_for_criteria_judge():
    assert case_missing_input_reason("criteria_judge", {}, {}) == "needs criteria"
    assert case_missing_input_reason("criteria_judge", {}, {"metadata": {}}) == "needs criteria"
    assert (
        case_missing_input_reason("criteria_judge", {}, {"metadata": {"criteria": []}})
        == "needs criteria"
    )
    assert case_missing_input_reason("criteria_judge", {"criteria": THREE_CRITERIA}, {}) is None
    assert case_missing_input_reason("criteria_judge", {}, {"criteria": THREE_CRITERIA}) is None
    assert (
        case_missing_input_reason(
            "criteria_judge", {}, {"metadata": {"criteria": THREE_CRITERIA}}
        )
        is None
    )
    assert (
        missing_input_reason("criteria_judge", {}, "a contract run")
        == "needs criteria: set `criteria` in the contract, or use dataset mode"
    )
    assert missing_input_reason("criteria_judge", {"criteria": THREE_CRITERIA}, "a contract run") is None


@pytest.mark.asyncio
async def test_dataset_runner_per_case_criteria_and_skips_cases_without_criteria():
    from core.dataset import Dataset, EvaTestCase
    from core.plugins import make_manager
    from core.runner import Runner

    prompts_seen: list[str] = []

    class SmartJudge:
        async def complete(self, messages):
            content = messages[0]["content"]
            prompts_seen.append(content)
            verdicts = []
            if "check_paris" in content:
                verdicts.append(
                    {"id": "check_paris", "reasoning": "Mentions Paris.", "applicable": True, "score": 0.9}
                )
            if "check_rome" in content:
                verdicts.append(
                    {"id": "check_rome", "reasoning": "Wrong city.", "applicable": True, "score": 0.1}
                )
            comp = MagicMock()
            comp.content = json.dumps({"verdicts": verdicts})
            return comp

    async def fake_agent(prompt: str, target: str) -> str:
        return f"answer to {prompt}"

    ds = Dataset(
        name="per-case-criteria-ds",
        target="http://fake/agent",
        evaluators=[{"name": "criteria_judge", "mode": "threshold", "min_score": 0.5}],
        tests=[
            EvaTestCase(
                id="t1",
                input="Capital of France?",
                metadata={"criteria": [{"id": "check_paris", "criterion": "Mentions Paris"}]},
            ),
            EvaTestCase(
                id="t2",
                input="Capital of Italy?",
                metadata={"criteria": [{"id": "check_rome", "criterion": "Mentions Rome"}]},
            ),
            EvaTestCase(id="t3", input="No criteria case", metadata={}),
        ],
    )
    run = await Runner(
        pm=make_manager(), call_agent=fake_agent, llm_adapter=SmartJudge(), concurrency="parallel"
    ).execute(ds)

    assert len(prompts_seen) == 2
    by_test = {r.test_id: r for r in run.results}
    assert set(by_test.keys()) == {"t1", "t2"}
    assert by_test["t1"].passed is True
    assert [c["id"] for c in by_test["t1"].score.metadata["criteria"]] == ["check_paris"]
    assert by_test["t2"].passed is False
    assert [c["id"] for c in by_test["t2"].score.metadata["criteria"]] == ["check_rome"]
    assert "t3 (criteria_judge): needs criteria" in run.skipped


@pytest.mark.asyncio
async def test_dataset_runner_per_case_criteria_override_with_static_fallback():
    from core.dataset import Dataset, EvaTestCase
    from core.plugins import make_manager
    from core.runner import Runner

    class SmartJudge:
        async def complete(self, messages):
            content = messages[0]["content"]
            verdicts = []
            if "case_override" in content:
                verdicts.append(
                    {"id": "case_override", "reasoning": "Override met.", "applicable": True, "score": 1.0}
                )
            else:
                verdicts.append(
                    {"id": "static_crit", "reasoning": "Static met.", "applicable": True, "score": 0.8}
                )
            comp = MagicMock()
            comp.content = json.dumps({"verdicts": verdicts})
            return comp

    async def fake_agent(prompt: str, target: str) -> str:
        return "ok"

    ds = Dataset(
        name="override-ds",
        target="http://fake/agent",
        evaluators=[
            {
                "name": "criteria_judge",
                "mode": "threshold",
                "min_score": 0.5,
                "criteria": [{"id": "static_crit", "criterion": "Static rule"}],
            }
        ],
        tests=[
            EvaTestCase(
                id="t_override",
                input="q1",
                metadata={"criteria": [{"id": "case_override", "criterion": "Per-case rule"}]},
            ),
            EvaTestCase(id="t_static", input="q2"),
        ],
    )
    run = await Runner(
        pm=make_manager(), call_agent=fake_agent, llm_adapter=SmartJudge()
    ).execute(ds)

    by_test = {r.test_id: r for r in run.results}
    assert [c["id"] for c in by_test["t_override"].score.metadata["criteria"]] == ["case_override"]
    assert [c["id"] for c in by_test["t_static"].score.metadata["criteria"]] == ["static_crit"]
    assert run.passed is True


@pytest.mark.asyncio
async def test_conversation_runner_per_case_criteria_and_skip():
    from core.dataset import ConversationDataset
    from core.models import ConversationTestCase, Turn
    from core.plugins import make_manager
    from core.runner import Runner

    prompts_seen: list[str] = []

    class ConvJudge:
        async def complete(self, messages):
            content = messages[0]["content"]
            prompts_seen.append(content)
            comp = MagicMock()
            comp.content = json.dumps(
                {
                    "verdicts": [
                        {
                            "id": "remembers_alice",
                            "reasoning": "Agent recalled Alice.",
                            "applicable": True,
                            "score": 0.95,
                        }
                    ]
                }
            )
            return comp

    async def fake_agent(prompt: str, target: str, messages=None) -> str:
        return "Sure thing, Alice!"

    ds = ConversationDataset(
        name="conv-criteria-ds",
        target="http://fake/agent",
        evaluators=[{"name": "criteria_judge", "mode": "threshold", "min_score": 0.5}],
        tests=[
            ConversationTestCase(
                id="conv-1",
                turns=[
                    Turn(role="user", content="My name is Alice."),
                    Turn(role="user", content="Who am I?"),
                ],
                metadata={
                    "criteria": [
                        {"id": "remembers_alice", "criterion": "Addresses the user as Alice"}
                    ]
                },
            ),
            ConversationTestCase(
                id="conv-2",
                turns=[Turn(role="user", content="Hello")],
                metadata={},
            ),
        ],
    )
    run = await Runner(
        pm=make_manager(), call_agent=fake_agent, llm_adapter=ConvJudge(), concurrency="sequential"
    ).execute(ds)

    assert len(prompts_seen) == 1
    assert "Addresses the user as Alice" in prompts_seen[0]
    assert "My name is Alice." in prompts_seen[0]
    assert len(run.results) == 1
    assert run.results[0].test_id == "conv-1"
    assert run.results[0].passed is True
    assert [c["id"] for c in run.results[0].score.metadata["criteria"]] == ["remembers_alice"]
    assert "conv-2 (criteria_judge): needs criteria" in run.skipped


def test_contract_mode_skips_criteria_judge_when_static_criteria_omitted(tmp_path):
    from unittest.mock import patch

    import yaml

    from cli.run_contract import evaluate_contract
    from core.llm import LiteLLMAdapter

    contract_path = tmp_path / "criteria_missing.yaml"
    contract_path.write_text(
        yaml.safe_dump(
            {
                "name": "criteria-contract-missing",
                "provider": "noop",
                "evaluators": [{"name": "criteria_judge", "mode": "threshold", "min_score": 0.5}],
            }
        )
    )
    with patch("litellm.acompletion", new_callable=AsyncMock) as m:
        report = evaluate_contract(
            contract_path,
            "Paris.",
            llm_adapter=LiteLLMAdapter("openai/judge-model"),
            prompt="Capital of France?",
        )

    m.assert_not_awaited()
    assert report.outcomes == []
    assert report.skipped_judge == [
        "criteria_judge: needs criteria: set `criteria` in the contract, or use dataset mode"
    ]

