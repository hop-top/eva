# server/gateway/evaluator.py — inline/sync response evaluator
from __future__ import annotations
import time
from dataclasses import dataclass, field
from typing import Any
from core.evaluators.judge_support import UsageCollector, run_judge_with_usage
from core.models import Contract, Result, Score, UsageRecord


@dataclass
class JudgeJob:
    """A judge evaluator bound to the request prompt it scores against.

    Judge evaluators score ``(prompt, response)`` through an async call, so the
    evaluator map holds one of these in place of a sync ``.run`` evaluator.
    """

    evaluator: Any
    prompt: str
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class EvaluationResult:
    passed: bool
    violations: list[dict] = field(default_factory=list)
    results: list[Result] = field(default_factory=list)
    judge_usage: list[UsageRecord] = field(default_factory=list)


async def evaluate_response(
    response_text: str,
    contract: Contract,
    context: dict,
    evaluator_map: dict | None = None,
) -> EvaluationResult:
    """Run all evaluators in contract against response_text. Returns EvaluationResult."""
    if evaluator_map is None:
        evaluator_map = {}

    violations: list[dict] = []
    results: list[Result] = []
    judge_usage: list[UsageRecord] = []

    for ref in contract.evaluators:
        evaluator = evaluator_map.get(ref.name)
        if evaluator is None:
            # Unknown evaluator — skip gracefully
            continue

        t0 = time.monotonic()
        if isinstance(evaluator, JudgeJob):
            score, usage = await run_judge_with_usage(
                evaluator.evaluator,
                evaluator.prompt,
                response_text,
                **evaluator.context,
            )
            judge_usage.extend(usage)
        elif getattr(evaluator, "needs_llm", False) and callable(
            getattr(evaluator, "evaluate", None)
        ):
            score, usage = await run_judge_with_usage(evaluator, "", response_text)
            judge_usage.extend(usage)
        else:
            with UsageCollector(evaluator) as collector:
                score: Score = evaluator.run(response_text)
            judge_usage.extend(collector.to_usage_records())
        duration_ms = int((time.monotonic() - t0) * 1000)

        result = Result(
            test_id=context.get("request_id", "unknown"),
            evaluator=ref.name,
            score=score,
            mode=ref.mode,
            min_score=ref.min_score,
            duration_ms=duration_ms,
            trace_id=context.get("trace_id"),
        )
        results.append(result)

        if not result.passed:
            violations.append(
                {
                    "evaluator": ref.name,
                    "score": score.value,
                    "reason": score.reason,
                }
            )

    return EvaluationResult(
        passed=len(violations) == 0,
        violations=violations,
        results=results,
        judge_usage=judge_usage,
    )
