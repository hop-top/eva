# core/evaluators/threshold_rule.py
"""Shared default pass rule for evaluators scored as satisfied / total.

``threshold`` (default 1.0 = everything satisfied) is the score that passes.
Used by ``key_facts`` (facts) and ``call_rules`` (checks); see ``pass_rules``.
"""
from __future__ import annotations

from typing import Callable


def threshold_pass_rule(
    name: str,
    unit: str,
    error_cls: Callable[[str], Exception],
    config: dict,
    mode: str | None,
    min_score: float | None,
) -> tuple[str, float] | None:
    """``(mode, min_score)`` or ``None`` (keep the defaults).

    ``mode`` / ``min_score`` are what the user set (``None`` = not set).
    Unset: ``mode: threshold`` with ``min_score = threshold``. Explicit
    ``binary`` / ``warn`` are kept (``None``); an explicit ``min_score`` wins
    and implies ``threshold`` mode. A setting that contradicts an explicit
    ``threshold`` raises ``error_cls``.
    """
    threshold_set = "threshold" in config
    threshold = config.get("threshold", 1.0)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        return None  # the evaluator factory reports the bad threshold
    if min_score is not None and threshold_set and abs(min_score - threshold) > 1e-9:
        raise error_cls(
            f"{name}: threshold {threshold:g} conflicts with min_score "
            f"{min_score:g}; set one of them"
        )
    if mode == "binary" and threshold_set and threshold != 1.0:
        raise error_cls(
            f"{name}: threshold {threshold:g} conflicts with mode: binary "
            f"(needs every {unit}); use mode: threshold or drop mode"
        )
    if mode in ("binary", "warn"):
        return None
    return "threshold", float(threshold if min_score is None else min_score)
