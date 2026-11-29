# cli/run_contract.py
"""Standalone contract evaluation — `eva run --contract <file> --input <file>`.

No gateway, no agent call. Loads a contract YAML + an input artifact, runs
each contract evaluator against the input, returns exit 0 on full pass and
exit 1 on any failure (exit 2 on bad input/yaml/io).

Reuses the same built-in evaluator dispatch as the gateway
(`core.evaluators.builtin`) so behaviour matches `POST /v1/contract/invoke`.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from core.contract import ContractValidationError, load_contract
from core.evaluators.builtin import BUILTIN_EVALUATOR_FACTORIES
from core.evaluators.errors import JudgeAdapterRequired, build_evaluator
from core.evaluators.judge_support import (  # noqa: F401  (JUDGE_* re-exported)
    JUDGE_NEEDS,
    JUDGE_PROMPT_ONLY,
    NO_JUDGE_REASON,
    UsageCollector,
    build_judge,
    judge_skip_reason,
    run_judge,
    run_judge_with_usage,
)
from core.evaluators.prose_assertion import ProseAssertionEvaluator
from core.models import Score, UsageRecord


EXIT_PASS = 0
EXIT_EVAL_FAIL = 1
EXIT_BAD_INPUT = 2


@dataclass
class EvaluatorOutcome:
    name: str
    mode: str
    min_score: float
    score: float
    passed: bool
    reason: str | None
    duration_ms: int
    applicable: bool = True


@dataclass
class ContractRunReport:
    contract: str
    passed: bool
    duration_ms: int
    outcomes: list[EvaluatorOutcome] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # judge-based evaluators not run, as "<name>: <reason>"
    skipped_judge: list[str] = field(default_factory=list)
    judge_tokens: int = 0
    judge_cost_usd: float | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "contract": self.contract,
                "passed": self.passed,
                "duration_ms": self.duration_ms,
                "evaluators": [
                    {
                        "name": o.name,
                        "mode": o.mode,
                        "min_score": o.min_score,
                        "score": o.score,
                        "passed": o.passed,
                        "applicable": o.applicable,
                        "reason": o.reason,
                        "duration_ms": o.duration_ms,
                    }
                    for o in self.outcomes
                ],
                "skipped": self.skipped,
                "skipped_judge": self.skipped_judge,
                "judge_tokens": self.judge_tokens,
                "judge_cost_usd": self.judge_cost_usd,
            },
            indent=2,
        )


def _load_text(path_or_dash: str, what: str) -> str:
    """Load text from file path or stdin (`-`).

    Raises ValueError if the text is not valid UTF-8 (binary file or wrong
    encoding) — caught by run_contract_cli and surfaced as EXIT_BAD_INPUT.
    """
    if path_or_dash == "-":
        try:
            return sys.stdin.read()
        except UnicodeDecodeError as e:
            raise ValueError(
                f"stdin {what} is not valid UTF-8 text: {e}"
            ) from e
    path = Path(path_or_dash)
    if not path.exists():
        raise FileNotFoundError(f"{what.capitalize()} file not found: {path_or_dash}")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(
            f"{what} file '{path}' is not valid UTF-8 text: {e}"
        ) from e


def _load_input(input_path: str) -> str:
    """Load the response artifact (file path or stdin `-`)."""
    return _load_text(input_path, "input")


def _passed(
    score: float, mode: str, min_score: float, *, applicable: bool = True
) -> bool:
    """Decide pass/fail per evaluator mode.

    NOTE: keep in sync with core/models.py::Result.compute_passed
    (the canonical pass-decision used by the gateway via the Result
    pydantic model). This duplicate exists to avoid pulling pydantic
    + the eva[server] extras into the standalone CLI. If you change
    either, update both.
    """
    if applicable is False:
        return True
    if mode == "warn":
        return True
    if mode == "threshold":
        return score >= min_score
    # binary (default)
    return score == 1.0


RUNNER = "a contract run"
NO_PROMPT_REASON = (
    "judge evaluators need the request prompt: pass --prompt or --prompt-file"
)


async def _run_judges(
    jobs: list[tuple[Any, str]], prompt: str
) -> tuple[list[tuple[Score, int]], list[UsageRecord]]:
    """Run judge evaluators in one event loop; a failed call yields a 0.0 Score."""
    results: list[tuple[Score, int]] = []
    usage_records: list[UsageRecord] = []
    for ev, response_text in jobs:
        t0 = time.monotonic()
        score, usage = await run_judge_with_usage(ev, prompt, response_text)
        results.append((score, int((time.monotonic() - t0) * 1000)))
        usage_records.extend(usage)
    return results, usage_records


def _summarize_judge_usage(usage_records: list[UsageRecord]) -> tuple[int, float | None]:
    judge_tokens = sum(u.total_tokens or 0 for u in usage_records)
    if not usage_records:
        return judge_tokens, None
    if any(u.estimated_cost_usd is None for u in usage_records):
        return judge_tokens, None
    return judge_tokens, sum(
        u.estimated_cost_usd for u in usage_records if u.estimated_cost_usd is not None
    )


def _outcome(ref, score: Score, dur_ms: int) -> EvaluatorOutcome:
    applicable = (score.metadata or {}).get("applicable") is not False
    return EvaluatorOutcome(
        name=ref.name,
        mode=ref.mode,
        min_score=ref.min_score,
        score=score.value,
        passed=_passed(
            score.value, ref.mode, ref.min_score, applicable=applicable
        ),
        reason=score.reason,
        duration_ms=dur_ms,
        applicable=applicable,
    )


def evaluate_contract(
    contract_path: Path,
    response_text: str,
    llm_adapter: Any = None,
    prompt: str | None = None,
) -> ContractRunReport:
    """Run all evaluators in `contract_path` against `response_text`.

    Returns a ContractRunReport with one outcome per recognised evaluator.
    Unknown evaluators (no factory) are recorded under `skipped`. Judge-based
    evaluators run when `llm_adapter` and `prompt` are both given and the
    evaluator needs nothing else; otherwise they land under `skipped_judge`
    with a reason.
    """
    # YAMLError → ValueError so callers see a uniform "bad input" exception
    # (load_contract lets YAMLError bubble; CLI layer maps ValueError → exit 2).
    try:
        contract = load_contract(contract_path)
    except yaml.YAMLError as e:
        raise ValueError(f"Malformed contract YAML: {e}") from e
    except ContractValidationError as e:
        raise ValueError(str(e)) from e

    started = time.monotonic()

    skipped: list[str] = []
    skipped_judge: list[str] = []
    # Slots keep contract order: a finished EvaluatorOutcome, or a pending
    # (ref, evaluator) judge job filled in after the judge calls ran.
    slots: list[Any] = []
    jobs: list[tuple[Any, str]] = []
    sync_judge_usage: list[UsageRecord] = []

    # One evaluator per ref (duplicate names with distinct configs supported —
    # e.g. two `contains` checks with different substrings). Per-evaluator
    # config (substring, pattern, schema, …) flows via __pydantic_extra__
    # since EvaluatorRef sets extra="allow" (T-0260) — same path as gateway.
    for ref in contract.evaluators:
        factory = BUILTIN_EVALUATOR_FACTORIES.get(ref.name)
        if factory is None:
            skipped.append(ref.name)
            continue
        cfg = ref.__pydantic_extra__ or {}
        # Judge-based factories raise JudgeAdapterRequired without an adapter
        # (see core/evaluators/builtin.py:_require_llm). Probe without one so
        # non-judge evaluators (incl. prose_assertion) behave as before; any
        # other failure is an EvaluatorConfigError (a ValueError: exit 2).
        try:
            ev = build_evaluator(ref.name, factory, cfg, None)
        except JudgeAdapterRequired as e:
            why = judge_skip_reason(ref.name, cfg, e, llm_adapter, RUNNER)
            if why is None and prompt is None:
                why = NO_PROMPT_REASON
            if why is None:
                ev, why = build_judge(factory, cfg, llm_adapter)
            if why is not None:
                skipped_judge.append(f"{ref.name}: {why}")
                continue
            slots.append((ref, len(jobs)))
            jobs.append((ev, response_text))
            continue
        if isinstance(ev, ProseAssertionEvaluator) and ev.needs_llm:
            effective_adapter = (
                llm_adapter if llm_adapter is not None else ev.llm_adapter
            )
            if effective_adapter is None:
                skipped_judge.append(f"{ref.name}: {NO_JUDGE_REASON}")
                continue
            ev, why = build_judge(factory, cfg, effective_adapter)
            if why is not None:
                skipped_judge.append(f"{ref.name}: {why}")
                continue
            slots.append((ref, len(jobs)))
            jobs.append((ev, response_text))
            continue
        t0 = time.monotonic()
        with UsageCollector(ev) as collector:
            score: Score = ev.run(response_text)
        sync_judge_usage.extend(collector.to_usage_records())
        dur_ms = int((time.monotonic() - t0) * 1000)
        slots.append(_outcome(ref, score, dur_ms))

    if jobs:
        judged, async_judge_usage = asyncio.run(_run_judges(jobs, prompt or ""))
    else:
        judged, async_judge_usage = [], []
    judge_tokens, judge_cost_usd = _summarize_judge_usage(
        sync_judge_usage + async_judge_usage
    )
    outcomes: list[EvaluatorOutcome] = []
    for slot in slots:
        if isinstance(slot, EvaluatorOutcome):
            outcomes.append(slot)
        else:
            ref, idx = slot
            score, dur_ms = judged[idx]
            outcomes.append(_outcome(ref, score, dur_ms))
    overall_pass = all(o.passed for o in outcomes if o.applicable)

    total_ms = int((time.monotonic() - started) * 1000)
    return ContractRunReport(
        contract=contract.name,
        passed=overall_pass,
        duration_ms=total_ms,
        outcomes=outcomes,
        skipped=skipped,
        skipped_judge=skipped_judge,
        judge_tokens=judge_tokens,
        judge_cost_usd=judge_cost_usd,
    )


def _format_text(report: ContractRunReport, quiet: bool) -> str:
    """Human-readable output. Mirrors `eva run --no-tui` style."""
    lines: list[str] = []
    lines.append(f"Contract: {report.contract}")
    for o in report.outcomes:
        if quiet and o.passed:
            continue
        icon = "N/A" if not o.applicable else ("PASS" if o.passed else "FAIL")
        head = f"  [{icon}] {o.name} (mode={o.mode}, score={o.score:.2f}, {o.duration_ms}ms)"
        lines.append(head)
        if o.reason and (not o.passed or not o.applicable):
            lines.append(f"    reason: {o.reason}")
    if report.skipped:
        lines.append(f"  skipped (no factory): {', '.join(report.skipped)}")
    for entry in report.skipped_judge:
        name, _, reason = entry.partition(": ")
        lines.append(f"  skipped: {name} ({reason})")
    status = "PASSED" if report.passed else "FAILED"
    counted = [o for o in report.outcomes if o.applicable]
    n_pass = sum(1 for o in counted if o.passed)
    na_count = len(report.outcomes) - len(counted)
    na_suffix = f" ({na_count} N/A)" if na_count else ""
    lines.append(
        f"\n{status}  {n_pass}/{len(counted)} evaluators{na_suffix}  ({report.duration_ms}ms)"
    )
    return "\n".join(lines)


def run_contract_cli(
    contract: Path,
    input_path: str,
    fmt: str,
    quiet: bool,
    stdout=None,
    stderr=None,
    prompt: str | None = None,
    prompt_file: str | None = None,
) -> int:
    """Entry point used by `cli/main.py` and tests. Returns the exit code.

    `prompt` / `prompt_file` (`-` = stdin) give judge evaluators the request
    prompt; at most one of them.
    """
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    try:
        if prompt is not None and prompt_file is not None:
            raise ValueError("--prompt and --prompt-file are mutually exclusive")
        if prompt_file is not None:
            if prompt_file == "-" and input_path == "-":
                raise ValueError(
                    "--prompt-file - and --input - both read stdin; use a file for one"
                )
            prompt = _load_text(prompt_file, "prompt file")
        if prompt is not None and not prompt.strip():
            raise ValueError("prompt is empty")
    except FileNotFoundError as e:
        print(f"Error: {e}", file=err)
        return EXIT_BAD_INPUT
    except ValueError as e:
        print(f"Error: {e}", file=err)
        return EXIT_BAD_INPUT
    except OSError as e:
        print(f"Error reading prompt: {e}", file=err)
        return EXIT_BAD_INPUT

    try:
        response_text = _load_input(input_path)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=err)
        return EXIT_BAD_INPUT
    except ValueError as e:
        # Raised by _load_input on UnicodeDecodeError (binary input).
        print(f"Error: {e}", file=err)
        return EXIT_BAD_INPUT
    except OSError as e:
        print(f"Error reading input: {e}", file=err)
        return EXIT_BAD_INPUT

    try:
        from core.config import find_and_load_config
        from core.llm import build_llm_adapter

        llm_adapter = build_llm_adapter(find_and_load_config())
        report = evaluate_contract(
            contract, response_text, llm_adapter=llm_adapter, prompt=prompt
        )
    except FileNotFoundError as e:
        print(f"Error: {e}", file=err)
        return EXIT_BAD_INPUT
    except ValueError as e:
        print(f"Error: {e}", file=err)
        return EXIT_BAD_INPUT

    if fmt == "json":
        # JSON always to the report sink: stdout on pass, stderr on fail
        # (so CI scripts can pipe stdout safely on success).
        sink = out if report.passed else err
        print(report.to_json(), file=sink)
    else:
        text = _format_text(report, quiet=quiet)
        sink = out if report.passed else err
        print(text, file=sink)

    return EXIT_PASS if report.passed else EXIT_EVAL_FAIL
