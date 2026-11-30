# core/preflight.py
"""Preflight gate for dataset runs.

A dataset may declare ``preflight:``. The run then executes a small group
first (flagged cases, else the first N cases of each category), evaluates the
pass ratio, and stops early when the target is clearly broken or far below
par. A consecutive-target-error breaker watches the whole run.

Everything here is decided from case outcomes the runner already computes;
no target call is made by this module.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.categories import UNCATEGORISED, CaseOutcome, CategoryScore, case_labels

STOP_RATIO = "preflight_ratio"
STOP_CATEGORY = "preflight_category"
STOP_TARGET_ERRORS = "target_errors"

STOP_MESSAGES = {
    STOP_RATIO: "preflight pass ratio below the minimum",
    STOP_CATEGORY: "every preflight case of a category failed",
    STOP_TARGET_ERRORS: "consecutive target errors reached the limit",
}


class PreflightConfig(BaseModel):
    """``preflight:`` block of a dataset."""

    model_config = ConfigDict(extra="forbid")

    per_category: int = Field(default=2, ge=1)
    min_pass_ratio: float = Field(default=0.5, ge=0.0, le=1.0)
    on_category_zero: Literal["skip", "stop", "ignore"] = "skip"
    max_consecutive_target_errors: int = Field(default=3, ge=1)

    @field_validator(
        "per_category", "min_pass_ratio", "max_consecutive_target_errors",
        mode="before",
    )
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("must be a number, not a boolean")  # noqa: TRY004
        return v


class PreflightTable(BaseModel):
    """What the gate looked at: serialised with the run."""

    cases: list[str] = []
    per_category: dict[str, CategoryScore] = {}
    pass_ratio: float | None = None
    min_pass_ratio: float = 0.5
    on_category_zero: str = "skip"
    failed_categories: list[str] = []


# Run fields the gate adds; left out of a run's JSON when no gate was active.
GATE_RUN_FIELDS = frozenset({
    "stopped_early", "stop_reason", "skipped_categories", "not_run",
    "not_run_by_category", "preflight",
})


def group_of(test: Any) -> str:
    return case_labels(getattr(test, "metadata", None))[0] or UNCATEGORISED


def select_preflight(tests: list[Any], cfg: PreflightConfig) -> list[Any]:
    """The preflight set, in dataset order. Flagged cases
    (``metadata.preflight: true``) win; a category with none flagged
    contributes its first ``per_category`` cases. Cases without a category
    form one group."""
    groups: dict[str, list[Any]] = {}
    for t in tests:
        groups.setdefault(group_of(t), []).append(t)
    chosen: set[str] = set()
    for members in groups.values():
        flagged = [
            t for t in members
            if (getattr(t, "metadata", None) or {}).get("preflight") is True
        ]
        picked = flagged or members[: cfg.per_category]
        chosen.update(t.id for t in picked)
    return [t for t in tests if t.id in chosen]


@dataclass
class GateRun:
    """Outcome of a gated execution."""

    tests: list[Any] = field(default_factory=list)  # cases that ran, in order
    attempts_by_case: list[list[Any]] = field(default_factory=list)
    run_fields: dict[str, Any] = field(default_factory=dict)  # extra Run kwargs


def _rate(passed: int, total: int) -> float | None:
    return passed / total if total else None


async def run_gated(
    tests: list[Any],
    cfg: PreflightConfig,
    *,
    repeat: int,
    width: int,
    run_attempt: Callable[[Any, int], Awaitable[Any]],
    case_outcome: Callable[[list[Any]], CaseOutcome],
) -> GateRun:
    """Run ``tests`` preflight-first. ``run_attempt(test, i)`` runs one
    attempt and returns a record with ``.target_error``; ``case_outcome``
    folds a case's attempt records into its case-level outcome. Cases run in
    waves of ``width`` (1 when sequential); the breaker is checked after each
    case in order, and between waves."""
    import asyncio

    pre = select_preflight(tests, cfg)
    pre_ids = {t.id for t in pre}
    rest = [t for t in tests if t.id not in pre_ids]

    out = GateRun()
    state = {"streak": 0, "reason": None}

    async def run_wave(batch: list[Any]) -> list[tuple[Any, list[Any]]]:
        flat = await asyncio.gather(*[
            run_attempt(t, i) for t in batch for i in range(repeat)
        ])
        done = []
        for n, t in enumerate(batch):
            recs = list(flat[n * repeat : (n + 1) * repeat])
            out.tests.append(t)
            out.attempts_by_case.append(recs)
            done.append((t, recs))
            errored = all(r.target_error for r in recs)
            state["streak"] = state["streak"] + 1 if errored else 0
            if (
                state["reason"] is None
                and state["streak"] >= cfg.max_consecutive_target_errors
            ):
                state["reason"] = STOP_TARGET_ERRORS
        return done

    async def run_phase(batch: list[Any]) -> list[tuple[Any, list[Any]]]:
        done: list[tuple[Any, list[Any]]] = []
        for i in range(0, len(batch), max(1, width)):
            done += await run_wave(batch[i : i + max(1, width)])
            if state["reason"] is not None:
                break
        return done

    pre_done = await run_phase(pre)

    table = PreflightTable(
        cases=[t.id for t in pre],
        min_pass_ratio=cfg.min_pass_ratio,
        on_category_zero=cfg.on_category_zero,
    )
    per_cat: dict[str, CategoryScore] = {}
    for t, recs in pre_done:
        oc = case_outcome(recs)
        if not oc.scored:
            continue
        s = per_cat.setdefault(group_of(t), CategoryScore())
        s.total += 1
        s.passed += 1 if oc.passed else 0
    table.per_category = per_cat
    total = sum(s.total for s in per_cat.values())
    passed = sum(s.passed for s in per_cat.values())
    table.pass_ratio = _rate(passed, total)
    table.failed_categories = [
        c for c, s in per_cat.items() if s.total and s.passed == 0
    ]

    skipped: list[str] = []
    if state["reason"] is None:
        if table.pass_ratio is not None and table.pass_ratio < cfg.min_pass_ratio:
            state["reason"] = STOP_RATIO
        elif table.failed_categories:
            if cfg.on_category_zero == "stop":
                state["reason"] = STOP_CATEGORY
            elif cfg.on_category_zero == "skip":
                skipped = list(table.failed_categories)
    if state["reason"] is None:
        runnable = [t for t in rest if group_of(t) not in skipped]
        await run_phase(runnable)

    ran_ids = {t.id for t in out.tests}
    not_run: dict[str, int] = {}
    for t in tests:
        if t.id not in ran_ids:
            g = group_of(t)
            not_run[g] = not_run.get(g, 0) + 1
    out.run_fields = {
        "stopped_early": state["reason"] is not None,
        "stop_reason": state["reason"],
        "skipped_categories": skipped,
        "not_run": sum(not_run.values()),
        "not_run_by_category": not_run,
        "preflight": table,
    }
    return out


def preflight_plan(tests: list[Any], cfg: PreflightConfig) -> dict[str, list[str]]:
    """Preflight case ids per category (``--dry-run``), in dataset order."""
    plan: dict[str, list[str]] = {}
    for t in select_preflight(tests, cfg):
        plan.setdefault(group_of(t), []).append(t.id)
    return plan


def format_stop_lines(run: Any) -> list[str]:
    """Text lines for a gated run: the stop banner, the preflight table and
    the skipped categories. Empty when the run had no gate."""
    pf = getattr(run, "preflight", None)
    if pf is None:
        return []
    lines: list[str] = []
    ran = len(run.cases)
    if run.stopped_early:
        lines.append(
            f"RUN STOPPED EARLY ({run.stop_reason}): "
            f"{STOP_MESSAGES.get(run.stop_reason, run.stop_reason)}."
        )
        lines.append(
            f"Not a complete score: {ran} cases ran, {run.not_run} not run "
            "(no result stored; `eva run --missing` runs them)."
        )
    elif run.skipped_categories:
        lines.append(
            f"Categories skipped after preflight: {', '.join(run.skipped_categories)}; "
            f"{run.not_run} cases not run (no result stored; "
            "`eva run --missing` runs them)."
        )
        lines.append("Not a complete score: figures cover the cases that ran.")
    if run.stopped_early or run.skipped_categories:
        for cat, n in run.not_run_by_category.items():
            lines.append(f"  not run: {cat}: {n}")
    lines.append("Preflight (category: passed/total):")
    for cat, s in pf.per_category.items():
        lines.append(f"  {cat}: {s.passed}/{s.total}")
    if pf.pass_ratio is not None:
        lines.append(
            f"  pass ratio {pf.pass_ratio:.2f} (minimum {pf.min_pass_ratio:.2f})"
        )
    return lines
