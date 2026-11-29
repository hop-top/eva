# core/evaluators/judge_support.py
"""Shared helpers for running LLM-judge evaluators outside dataset mode.

Contract mode (`eva run --contract`) and the gateway both score a single
(prompt, response) pair with judge evaluators. They share: which judge
evaluators can run from that pair alone, why the others are skipped, and how a
failed judge call becomes a `Score` instead of an exception.
"""
from __future__ import annotations

from typing import Any

from core.models import Score

# Judge evaluators (factories that need an llm_adapter) split by what they read
# beyond (prompt, response). A caller that supplies nothing else skips those in
# JUDGE_NEEDS with a precise reason instead of guessing inputs.
JUDGE_PROMPT_ONLY = frozenset({
    "relevance", "hallucination", "tone", "task_completion", "safety",
    "plan_quality", "geval", "rag:answer_relevancy", "rag:faithfulness",
    "content:bias", "content:toxicity", "content:summarization",
    "content:prompt_alignment",
})
JUDGE_MULTI_TURN = frozenset({
    "knowledge_retention",
    "conversation_completeness",
    "turn_relevancy",
    "turn_faithfulness",
    "role_adherence",
})
JUDGE_PER_TURN = frozenset({
    "turn_relevancy",
    "turn_faithfulness",
})
# name -> (needed input, config key that supplies it, if any)
JUDGE_NEEDS: dict[str, tuple[str, str | None]] = {
    "tool_correctness": ("tool events", None),
    "argument_correctness": ("tool events", None),
    "tool_use": ("tool events", None),
    "step_efficiency": ("tool events", None),
    "plan_adherence": ("planned steps", None),
    "rag:contextual_relevancy": ("retrieval context", None),
    "rag:contextual_precision": ("retrieval context", None),
    "rag:contextual_recall": ("retrieval context", None),
    "ragas": ("retrieval context", None),
    "content:goal_accuracy": ("expected output", "expected_output"),
    "knowledge_retention": ("conversation history", None),
    "conversation_completeness": ("conversation history", None),
    "turn_relevancy": ("conversation history", None),
    "turn_faithfulness": ("conversation history", None),
    "role_adherence": ("conversation history", None),
}

NO_JUDGE_REASON = "no judge model configured"

_NEED_CONTEXT_KEY: dict[str, str] = {
    "tool events": "tool_events",
    "planned steps": "planned_steps",
    "retrieval context": "retrieval_context",
    "expected output": "expected_output",
    "conversation history": "conversation_history",
}

_EXTRA_CASE_NEEDS: dict[str, tuple[tuple[str, str, str | None], ...]] = {
    "rag:contextual_recall": (("expected output", "expected_output", "expected_output"),),
}


def case_missing_input_reason(
    name: str, cfg: dict, context: dict
) -> str | None:
    """Reason ``name`` cannot score one dataset case given ``context``, else None."""
    need = JUDGE_NEEDS.get(name)
    if need is None:
        return None
    label, cfg_key = need
    ctx_key = _NEED_CONTEXT_KEY[label]
    if not ((cfg_key and cfg.get(cfg_key)) or context.get(ctx_key)):
        return f"needs {label}"
    for extra_label, extra_ctx_key, extra_cfg_key in _EXTRA_CASE_NEEDS.get(name, ()):
        if not ((extra_cfg_key and cfg.get(extra_cfg_key)) or context.get(extra_ctx_key)):
            return f"needs {extra_label}"
    return None


def missing_input_reason(name: str, cfg: dict, runner: str) -> str | None:
    """Reason `name` cannot run from (prompt, response) alone, else None.

    ``runner`` names who is running it ("a contract run", "the gateway").
    """
    need = JUDGE_NEEDS.get(name)
    if need is None or (need[1] and cfg.get(need[1])):
        return None
    return (
        f"needs {need[0]}, which {runner} cannot supply (use dataset mode)"
        if not need[1]
        else f"needs {need[0]}: set `{need[1]}` in the contract, or use dataset mode"
    )


def judge_skip_reason(
    name: str,
    cfg: dict,
    factory_error: ValueError,
    llm_adapter: Any | None,
    runner: str,
) -> str | None:
    """Why a judge evaluator cannot run, before any prompt check; None if it can.

    ``factory_error`` is the ValueError its factory raised when built without an
    adapter (which is how a judge evaluator is told apart from the others).
    """
    if llm_adapter is None:
        return NO_JUDGE_REASON
    if name not in JUDGE_PROMPT_ONLY and name not in JUDGE_NEEDS:
        # Unclassified: never guess inputs for it.
        return str(factory_error)
    return missing_input_reason(name, cfg, runner)


def build_judge(factory: Any, cfg: dict, llm_adapter: Any) -> tuple[Any | None, str | None]:
    """Build the judge evaluator: ``(evaluator, None)`` or ``(None, reason)``."""
    try:
        return factory(cfg, llm_adapter), None
    except (KeyError, TypeError) as e:
        return None, f"invalid evaluator config ({e})"


async def run_judge(
    evaluator: Any,
    prompt: str,
    response: str,
    *,
    max_retries: int = 2,
    **context: Any,
) -> Score:
    """Score ``(prompt, response)`` with bounded retries on errors and parse failures."""
    attempts = max(0, max_retries) + 1
    last_score: Score | None = None
    last_exc: Exception | None = None
    for _ in range(attempts):
        try:
            score = await evaluator.evaluate(
                prompt=prompt, response=response, **context
            )
        except Exception as e:  # endpoint down, timeout, auth, ...
            last_exc = e
            last_score = None
            continue
        if (score.metadata or {}).get("parse_error") is True:
            last_score = score
            last_exc = None
            continue
        return score
    if last_score is not None:
        return last_score
    assert last_exc is not None
    msg = (str(last_exc).strip().splitlines() or [""])[0]
    return Score(
        value=0.0,
        reason=f"judge error: {type(last_exc).__name__}: {msg}".rstrip(": "),
    )
