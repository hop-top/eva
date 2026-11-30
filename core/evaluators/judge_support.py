# core/evaluators/judge_support.py
"""Shared helpers for running LLM-judge evaluators outside dataset mode.

Contract mode (`eva run --contract`) and the gateway both score a single
(prompt, response) pair with judge evaluators. They share: which judge
evaluators can run from that pair alone, why the others are skipped, and how a
failed judge call becomes a `Score` instead of an exception.
"""
from __future__ import annotations

import inspect
import json
import uuid
from contextvars import Token
from typing import Any
from unittest.mock import NonCallableMock

from core.costing import estimate_cost, provider_of
from core.evaluators.errors import JudgeAdapterRequired
from core.llm import _USAGE_LOG, LiteLLMAdapter, _extract_usage, record_completion
from core.models import Score, UsageRecord

# Judge evaluators (factories that need an llm_adapter) split by what they read
# beyond (prompt, response). A caller that supplies nothing else skips those in
# JUDGE_NEEDS with a precise reason instead of guessing inputs.
JUDGE_PROMPT_ONLY = frozenset({
    "relevance", "hallucination", "tone", "task_completion", "safety",
    "plan_quality", "geval", "rag:answer_relevancy",
    "rag:faithfulness", "content:bias", "content:toxicity",
    "content:summarization", "content:prompt_alignment",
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
    "criteria_judge": ("criteria", "criteria"),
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
    "criteria": "criteria",
    "conversation history": "conversation_history",
}

_EXTRA_CASE_NEEDS: dict[str, tuple[tuple[str, str, str | None], ...]] = {
    "rag:contextual_recall": (("expected output", "expected_output", "expected_output"),),
}


def _has_context_input(context: dict, ctx_key: str) -> bool:
    if context.get(ctx_key):
        return True
    if ctx_key == "criteria":
        metadata = context.get("metadata")
        if isinstance(metadata, dict) and metadata.get("criteria"):
            return True
    return False


def case_missing_input_reason(
    name: str, cfg: dict, context: dict
) -> str | None:
    """Reason ``name`` cannot score one dataset case given ``context``, else None."""
    need = JUDGE_NEEDS.get(name)
    if need is None:
        return None
    label, cfg_key = need
    ctx_key = _NEED_CONTEXT_KEY[label]
    if not ((cfg_key and cfg.get(cfg_key)) or _has_context_input(context, ctx_key)):
        return f"needs {label}"
    for extra_label, extra_ctx_key, extra_cfg_key in _EXTRA_CASE_NEEDS.get(name, ()):
        if not ((extra_cfg_key and cfg.get(extra_cfg_key)) or _has_context_input(context, extra_ctx_key)):
            return f"needs {extra_label}"
    return None


def missing_input_reason(
    name: str, cfg: dict, runner: str, *, has_history: bool = False
) -> str | None:
    """Reason `name` cannot run from (prompt, response) alone, else None.

    ``runner`` names who is running it ("a contract run", "the gateway").
    """
    if has_history and name in JUDGE_MULTI_TURN:
        return None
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
    *,
    has_history: bool = False,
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
    return missing_input_reason(name, cfg, runner, has_history=has_history)


def build_judge(factory: Any, cfg: dict, llm_adapter: Any) -> tuple[Any | None, str | None]:
    """Build the judge evaluator: ``(evaluator, None)`` or ``(None, reason)``."""
    try:
        return factory(cfg, llm_adapter), None
    except JudgeAdapterRequired:
        raise
    except (KeyError, TypeError, ValueError) as e:
        return None, f"invalid evaluator config ({e})"


_PATCHED_LLMS: dict[int, tuple[Any, Any, bool, int]] = {}


def _opt_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _iter_evaluator_llms(evaluator: Any) -> list[Any]:
    found: list[Any] = []
    seen_objs: set[int] = set()
    seen_llms: set[int] = set()

    def _get_attr(obj: Any, name: str) -> Any:
        if isinstance(obj, NonCallableMock):
            obj_dict = getattr(obj, "__dict__", None)
            return obj_dict.get(name) if isinstance(obj_dict, dict) else None
        return getattr(obj, name, None)

    def _walk(obj: Any) -> None:
        if obj is None or id(obj) in seen_objs:
            return
        seen_objs.add(id(obj))
        for attr in ("llm", "llm_adapter"):
            cand = _get_attr(obj, attr)
            if cand is not None and id(cand) not in seen_llms:
                complete = getattr(cand, "complete", None)
                if callable(complete):
                    seen_llms.add(id(cand))
                    found.append(cand)
        subs = _get_attr(obj, "evaluators")
        if isinstance(subs, (list, tuple)):
            for sub in subs:
                _walk(sub)

    _walk(evaluator)
    return found


def _completion_to_usage_record(
    completion: Any, invocation_id: str = ""
) -> UsageRecord | None:
    usage = _extract_usage(getattr(completion, "usage", None))
    raw_model = getattr(completion, "model", None)
    if not isinstance(raw_model, str) or not raw_model:
        if not usage:
            return None
        model = "unknown"
    else:
        model = raw_model

    raw_provider = getattr(completion, "provider", None)
    provider = (
        raw_provider
        if isinstance(raw_provider, str) and raw_provider
        else provider_of(None, model)
    )
    prompt_tokens = _opt_int(usage.get("prompt_tokens"))
    completion_tokens = _opt_int(usage.get("completion_tokens"))
    total_tokens = _opt_int(usage.get("total_tokens"))
    if total_tokens is None and (
        prompt_tokens is not None or completion_tokens is not None
    ):
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

    cost = estimate_cost(
        provider=provider,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    return UsageRecord(
        usage_id=str(uuid.uuid4()),
        invocation_id=invocation_id,
        scope="evaluator_judge",
        provider=provider,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        estimated_cost_usd=cost,
        raw_usage_json=json.dumps(usage),
    )


class UsageCollector:
    """Task-local collector for LLM judge completions without touching Score.metadata."""

    def __init__(self, evaluator: Any = None) -> None:
        self._evaluator = evaluator
        self.completions: list[Any] = []
        self._token: Token[list[Any] | None] | None = None
        self._patched_keys: list[int] = []

    def __enter__(self) -> "UsageCollector":
        self._token = _USAGE_LOG.set(self.completions)
        if self._evaluator is not None:
            for llm in _iter_evaluator_llms(self._evaluator):
                if isinstance(llm, LiteLLMAdapter):
                    continue
                key = id(llm)
                if key in _PATCHED_LLMS:
                    target, orig, had_attr, count = _PATCHED_LLMS[key]
                    _PATCHED_LLMS[key] = (target, orig, had_attr, count + 1)
                    self._patched_keys.append(key)
                    continue
                obj_dict = getattr(llm, "__dict__", None)
                had_attr = isinstance(obj_dict, dict) and "complete" in obj_dict
                orig = llm.complete

                async def _recorded_complete(*args: Any, _orig=orig, **kwargs: Any) -> Any:
                    res = _orig(*args, **kwargs)
                    if inspect.isawaitable(res):
                        res = await res
                    record_completion(res)
                    return res

                try:
                    setattr(llm, "complete", _recorded_complete)
                except (AttributeError, TypeError):
                    continue
                _PATCHED_LLMS[key] = (llm, orig, had_attr, 1)
                self._patched_keys.append(key)
        return self

    def __exit__(self, *_: Any) -> None:
        for key in reversed(self._patched_keys):
            entry = _PATCHED_LLMS.get(key)
            if entry is None:
                continue
            target, orig, had_attr, count = entry
            if count > 1:
                _PATCHED_LLMS[key] = (target, orig, had_attr, count - 1)
            else:
                _PATCHED_LLMS.pop(key, None)
                try:
                    if had_attr:
                        setattr(target, "complete", orig)
                    else:
                        delattr(target, "complete")
                except (AttributeError, TypeError):
                    pass
        self._patched_keys.clear()
        if self._token is not None:
            _USAGE_LOG.reset(self._token)
            self._token = None

    def to_usage_records(self, invocation_id: str = "") -> list[UsageRecord]:
        records: list[UsageRecord] = []
        for completion in self.completions:
            rec = _completion_to_usage_record(completion, invocation_id=invocation_id)
            if rec is not None:
                records.append(rec)
        return records


async def run_judge_with_usage(
    evaluator: Any,
    prompt: str,
    response: str,
    *,
    invocation_id: str = "",
    max_retries: int = 2,
    **context: Any,
) -> tuple[Score | None, list[UsageRecord]]:
    """Score ``(prompt, response)`` with bounded retries and return judge usage records.

    ``None`` is the evaluator's answer "not applicable to this case" (dataset
    evaluators such as ``tool_call_match`` return it); it is passed through,
    not retried.
    """
    attempts = max(0, max_retries) + 1
    last_score: Score | None = None
    last_exc: Exception | None = None
    with UsageCollector(evaluator) as collector:
        for _ in range(attempts):
            try:
                score = await evaluator.evaluate(
                    prompt=prompt, response=response, **context
                )
            except Exception as e:  # endpoint down, timeout, auth, ...
                last_exc = e
                last_score = None
                continue
            if score is None:
                return None, collector.to_usage_records(invocation_id=invocation_id)
            if (score.metadata or {}).get("parse_error") is True:
                last_score = score
                last_exc = None
                continue
            return score, collector.to_usage_records(invocation_id=invocation_id)
        usage_records = collector.to_usage_records(invocation_id=invocation_id)
    if last_score is not None:
        return last_score, usage_records
    assert last_exc is not None
    msg = (str(last_exc).strip().splitlines() or [""])[0]
    return (
        Score(
            value=0.0,
            reason=f"judge error: {type(last_exc).__name__}: {msg}".rstrip(": "),
        ),
        usage_records,
    )


async def run_judge_scored(
    evaluator: Any, prompt: str, response: str, **kwargs: Any
) -> tuple[Score, list[UsageRecord]]:
    """``run_judge_with_usage`` for callers that score one (prompt, response)
    pair with no dataset case (gateway, contract mode): they have nowhere to
    record "not applicable", so it becomes a failing score with a reason."""
    score, usage = await run_judge_with_usage(evaluator, prompt, response, **kwargs)
    if score is None:
        score = Score(
            value=0.0,
            reason="evaluator not applicable here: it scores dataset cases only",
        )
    return score, usage


async def run_judge(
    evaluator: Any,
    prompt: str,
    response: str,
    *,
    max_retries: int = 2,
    **context: Any,
) -> Score | None:
    """Score ``(prompt, response)`` with bounded retries on errors and parse failures."""
    score, _ = await run_judge_with_usage(
        evaluator, prompt, response, max_retries=max_retries, **context
    )
    return score  # None: not applicable
