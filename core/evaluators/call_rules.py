# core/evaluators/call_rules.py
"""CallRulesEvaluator: rules over the tool-call log; no judge, no reference order.

Many call orders are valid, so a case lists rules instead of one expected
sequence. Reads the same log as ``tool_call_match`` (``tool_events``) and
``metadata.call_rules``::

    metadata:
      call_rules:
        required: [read_guide, run_tests, commit]   # each called at least once
        forbidden: [force_push]                     # never called
        allowed: [read_guide, run_tests, commit]    # any other call is a violation
        before: [[read_guide, run_tests]]           # every run_tests after a read_guide; longer = in that order
        max_calls: 8                                # budget on the total
        last: commit                                # the final call
        args:
          - {tool: commit, arg: message, contains: [fix]}   # also one_of, not_contains
        counts:
          - {tool: run_check, min: 2}               # min and/or max calls to a tool
        any_of:                                     # each group: one alternative holds in full
          - [{last: commit}, {max_calls: 3}]

Each entry is one check; score = satisfied / total. The evaluator's
``threshold`` (default 1.0 = every check) is the passing score, as for
``key_facts``. The score metadata lists the checks and a per-facet summary.
"""
from __future__ import annotations

from typing import Any

from core.events import ToolCallEvent
from core.evaluators.call_rules_spec import RulesError, parse_rules
from core.evaluators.errors import EvaluatorConfigError
from core.evaluators.threshold_rule import threshold_pass_rule
from core.models import Score

_NAME = "call_rules"
_NO_CASE = (
    f"{_NAME}: needs a dataset case with metadata.call_rules and the "
    "tool-call log of a chat-target run; not available here"
)
FACETS = ("selection", "completeness", "guards", "order", "data_flow", "efficiency")


class CallRulesConfigError(EvaluatorConfigError):
    """Contradictory pass settings (``threshold`` vs ``mode``/``min_score``)."""

    def __init__(self, message: str):
        super().__init__(message, evaluator=_NAME)


class CallRulesEvaluator:
    evaluator_id = _NAME

    def __init__(self, threshold: float = 1.0):
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise ValueError("threshold must be a number in (0, 1]")
        if not 0 < threshold <= 1:
            raise ValueError("threshold must be in (0, 1]")
        self.threshold = float(threshold)

    def run(self, response: str) -> Score:
        """Contract mode / gateway: no case and no tool-call log reach here."""
        return Score(value=0.0, reason=_NO_CASE)

    async def evaluate(self, prompt: str, response: str, **context: Any) -> Score | None:
        """Score one case; ``None`` = not applicable (no ``metadata.call_rules``)."""
        meta = context.get("metadata") or {}
        rules = meta.get("call_rules") if isinstance(meta, dict) else None
        if rules is None:
            return None
        return self.check(context.get("tool_events") or [], rules)

    def check(self, events: list[ToolCallEvent], rules: Any) -> Score:
        try:
            checks = parse_rules(rules)
        except RulesError as e:
            return Score(value=0.0, reason=f"{_NAME}: error: invalid call_rules: {e}")
        results = []
        for c in checks:
            out = c.run(list(events))
            facet = c.facet
            if isinstance(out, tuple):  # counts: the failed bound names the facet
                facet, out = out
            results.append({"check": c.id, "facet": facet, "ok": out is None, "detail": out})
        total = len(results)
        ok = sum(r["ok"] for r in results)
        facets: dict[str, dict[str, int]] = {}
        for name in FACETS:
            rs = [r for r in results if r["facet"] == name]
            if rs:
                facets[name] = {"satisfied": sum(r["ok"] for r in rs), "total": len(rs)}
        meta = {
            "checks": results, "facets": facets, "satisfied": ok, "total": total,
            "calls": len(events),
        }
        bad = [r["detail"] for r in results if not r["ok"]]
        reason = None
        if bad:
            reason = f"{_NAME}: {len(bad)} of {total} checks violated: " + "; ".join(bad)
        return Score(value=ok / total, reason=reason, metadata=meta)


def make_call_rules(cfg: dict, _llm: Any = None) -> CallRulesEvaluator:
    return CallRulesEvaluator(threshold=cfg.get("threshold", 1.0))


def call_rules_pass_rule(
    config: dict, mode: str | None, min_score: float | None
) -> tuple[str, float] | None:
    """Default pass rule from ``threshold``; same behaviour as ``key_facts``."""
    return threshold_pass_rule(
        _NAME, "check", CallRulesConfigError, config, mode, min_score
    )
