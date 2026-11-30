# cli/observe.py
"""Observability CLI commands: runs, invocations, compare, failures, usage."""
from __future__ import annotations

from typing import Optional

import json
import typer
from rich.markup import escape
from rich.console import Console
from rich.table import Table

console = Console()
err_console = Console(stderr=True)

# ---------------------------------------------------------------------------
# Sub-apps
# ---------------------------------------------------------------------------

runs_app = typer.Typer(help="Query stored eval runs.")
invocations_app = typer.Typer(help="Query individual invocations.")
failures_app = typer.Typer(help="Inspect failed evaluations.")
usage_app = typer.Typer(help="Token and cost usage reports.")
store_app = typer.Typer(help="Maintain the state database.")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NA = "[dim]—[/dim]"


def _fmt_opt(v, fmt: str = "{}") -> str:
    return fmt.format(v) if v is not None else _NA


_FORMATS = ("text", "json")


def _check_format(fmt: str) -> str:
    """Validate --format; bad value exits 2 with the error on stderr."""
    if fmt not in _FORMATS:
        err_console.print(
            f"[red]Error:[/red] --format must be 'text' or 'json', got {fmt!r}"
        )
        raise typer.Exit(2)
    return fmt


def _emit_json(payload: dict) -> None:
    """Machine-readable output: one JSON object on stdout, no styling."""
    typer.echo(json.dumps(payload, indent=2))


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _run_json(run) -> dict:
    n_pass = sum(1 for x in run.results if x.passed)
    out = {
        "run_id": run.run_id,
        "dataset": run.dataset,
        "target": run.target,
        "status": "pass" if run.passed else "fail",
        "passed": run.passed,
        "started_at": _iso(run.started_at),
        "duration_ms": run.duration_ms,
        "summary": {"passed": n_pass, "total": len(run.results)},
    }
    if run.preflight is not None:
        out["stopped_early"] = run.stopped_early
        out["stop_reason"] = run.stop_reason
        out["not_run"] = run.not_run
    return out


def _storage(db: Optional[str] = None):
    from core.storage import SqliteStorage
    db_url = f"sqlite:///{db}" if db else "sqlite:///.eva/state.db"
    return SqliteStorage(db_url=db_url)


# ---------------------------------------------------------------------------
# eva runs list
# ---------------------------------------------------------------------------

@runs_app.command("list")
def runs_list(
    dataset: Optional[str] = typer.Option(None, "--dataset", help="Filter by dataset name."),
    target: Optional[str] = typer.Option(None, "--target", help="Filter by target URL."),
    status: Optional[str] = typer.Option(
        None, "--status", help="Filter by status: pass | fail."
    ),
    limit: int = typer.Option(50, "--limit", help="Max rows to return."),
    db: Optional[str] = typer.Option(None, "--db", help="Path to SQLite DB file."),
    fmt: str = typer.Option(
        "text", "--format", help="Output: 'text' (default) or 'json'."
    ),
) -> None:
    """List evaluation runs."""
    from core.query import list_runs

    _check_format(fmt)
    storage = _storage(db)
    runs = list_runs(storage, dataset=dataset, target=target, status=status, limit=limit)

    if fmt == "json":
        _emit_json({"runs": [_run_json(r) for r in runs]})
        raise typer.Exit(0)

    if not runs:
        console.print("[yellow]No runs found.[/yellow]")
        raise typer.Exit(0)

    table = Table(title="Runs", show_lines=False)
    table.add_column("Run ID", style="cyan", no_wrap=True)
    table.add_column("Dataset")
    table.add_column("Target")
    table.add_column("Status", justify="center")
    table.add_column("Score", justify="right")
    table.add_column("Started At")

    for r in runs:
        # Compute aggregate pass rate from results if present
        if r.results:
            n_pass = sum(1 for x in r.results if x.passed)
            score_str = f"{n_pass}/{len(r.results)}"
        else:
            score_str = _NA
        status_str = "[green]pass[/green]" if r.passed else "[red]fail[/red]"
        started = r.started_at.strftime("%Y-%m-%d %H:%M:%S") if r.started_at else _NA
        table.add_row(r.run_id, r.dataset, r.target, status_str, score_str, started)

    console.print(table)


# ---------------------------------------------------------------------------
# eva runs show
# ---------------------------------------------------------------------------

@runs_app.command("show")
def runs_show(
    run_id: str = typer.Option(..., "--run-id", help="Run ID to inspect."),
    db: Optional[str] = typer.Option(None, "--db", help="Path to SQLite DB file."),
    since: Optional[str] = typer.Option(
        None, "--since",
        help="Also report accuracy on cases whose metadata.added is on/after "
        "this ISO date (YYYY-MM-DD).",
    ),
    fmt: str = typer.Option(
        "text", "--format", help="Output: 'text' (default) or 'json'."
    ),
) -> None:
    """Show run details, per-category pass counts and its invocations."""
    from core.query import list_runs, list_invocations

    _check_format(fmt)
    since_date = _parse_since_or_exit(since)
    storage = _storage(db)
    runs = list_runs(storage, limit=1000)
    run = next((r for r in runs if r.run_id == run_id), None)

    if run is None:
        (err_console if fmt == "json" else console).print(
            f"[red]Run not found:[/red] {run_id}"
        )
        raise typer.Exit(1)

    if fmt == "json":
        from core.categories import category_scores, since_score
        from core.query import get_run_cases

        invocations = list_invocations(storage, run_id=run_id, limit=500)
        cases = get_run_cases(storage, run_id)
        _emit_json({
            "run": _run_json(run),
            "invocations": [_invocation_json(storage, i) for i in invocations],
            "results": [
                {
                    "test_id": x.test_id,
                    "evaluator": x.evaluator,
                    "passed": x.passed,
                    "score": x.score.value,
                    "reason": x.score.reason,
                }
                for x in run.results
            ],
            "categories": {
                name: score.model_dump()
                for name, score in category_scores(cases).items()
            },
            "since": (
                since_score(cases, since_date).model_dump() if since_date else None
            ),
            "cases": [c.model_dump() for c in cases],
        })
        raise typer.Exit(0)

    # Run summary
    started = run.started_at.strftime("%Y-%m-%d %H:%M:%S") if run.started_at else _NA
    status_str = "[green]pass[/green]" if run.passed else "[red]fail[/red]"
    console.print(f"[bold]Run:[/bold] {run.run_id}")
    console.print(f"  Dataset:    {run.dataset}")
    console.print(f"  Target:     {run.target}")
    console.print(f"  Status:     {status_str}")
    if run.stopped_early:
        console.print(
            f"  [red]Stopped early[/red] ({run.stop_reason}): partial score, "
            f"{run.not_run} cases not run"
        )
    console.print(f"  Started at: {started}")
    console.print(f"  Duration:   {run.duration_ms}ms")

    from core.categories import format_figures
    from core.query import get_run_cases
    from rich.markup import escape

    for line in format_figures(get_run_cases(storage, run_id), since_date):
        console.print(escape(line))

    # Invocations in this run
    invocations = list_invocations(storage, run_id=run_id, limit=500)

    if not invocations:
        console.print("\n[dim]No invocations recorded for this run.[/dim]")
        return

    table = Table(title=f"Invocations ({len(invocations)})", show_lines=False)
    table.add_column("Invocation ID", style="cyan", no_wrap=True)
    table.add_column("Test ID")
    table.add_column("Provider")
    table.add_column("Model")
    table.add_column("Status", justify="center")
    table.add_column("Duration", justify="right")
    table.add_column("Model latency", justify="right")
    table.add_column("Tokens (in/out)", justify="right")
    table.add_column("Contract")

    for inv in invocations:
        status_cell = _status_cell(inv.status)
        dur = f"{inv.duration_ms}ms" if inv.duration_ms is not None else _NA
        usage = [
            u for u in storage.get_usage_records(inv.invocation_id)
            if u.scope == "agent"
        ]
        lat = usage[0].latency_ms if usage else None
        tok = (
            f"{usage[0].prompt_tokens or 0}/{usage[0].completion_tokens or 0}"
            if usage else _NA
        )
        table.add_row(
            inv.invocation_id,
            _fmt_opt(inv.test_id),
            _fmt_opt(inv.provider),
            _fmt_opt(inv.model),
            status_cell,
            dur,
            _fmt_opt(lat, "{}ms"),
            tok,
            _fmt_opt(inv.contract_name),
        )

    console.print(table)


def _parse_since_or_exit(since: Optional[str]):
    if since is None:
        return None
    from core.categories import parse_since

    try:
        return parse_since(since)
    except ValueError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(2)

def _invocation_json(storage, inv) -> dict:
    usage = [
        u for u in storage.get_usage_records(inv.invocation_id)
        if u.scope == "agent"
    ]
    u = usage[0] if usage else None
    return {
        "invocation_id": inv.invocation_id,
        "test_id": inv.test_id,
        "provider": inv.provider,
        "model": inv.model,
        "status": inv.status,
        "duration_ms": inv.duration_ms,
        "model_latency_ms": u.latency_ms if u else None,
        "prompt_tokens": u.prompt_tokens if u else None,
        "completion_tokens": u.completion_tokens if u else None,
        "contract_name": inv.contract_name,
    }


def _status_cell(status: Optional[str]) -> str:
    if status == "pass":
        return "[green]pass[/green]"
    if status == "fail":
        return "[red]fail[/red]"
    if status == "upstream_error":
        return "[yellow]upstream_error[/yellow]"
    if status == "request_invalid":
        return "[yellow]request_invalid[/yellow]"
    return _fmt_opt(status)


# ---------------------------------------------------------------------------
# eva invocations show
# ---------------------------------------------------------------------------

@invocations_app.command("show")
def invocations_show(
    invocation_id: str = typer.Option(..., "--id", help="Invocation ID to inspect."),
    db: Optional[str] = typer.Option(None, "--db", help="Path to SQLite DB file."),
) -> None:
    """Show full detail for a single invocation."""
    from core.query import get_invocation_detail

    storage = _storage(db)
    detail = get_invocation_detail(storage, invocation_id)

    if not detail:
        console.print(f"[red]Invocation not found:[/red] {invocation_id}")
        raise typer.Exit(1)

    inv = detail["invocation"]
    started = inv.started_at.strftime("%Y-%m-%d %H:%M:%S") if inv.started_at else _NA
    console.print(f"[bold]Invocation:[/bold] {inv.invocation_id}")
    console.print(f"  Run ID:       {_fmt_opt(inv.run_id)}")
    console.print(f"  Source:       {inv.source}")
    console.print(f"  Dataset:      {_fmt_opt(inv.dataset)}")
    console.print(f"  Test ID:      {_fmt_opt(inv.test_id)}")
    console.print(f"  Target:       {inv.target}")
    console.print(f"  Provider:     {_fmt_opt(inv.provider)}")
    console.print(f"  Model:        {_fmt_opt(inv.model)}")
    console.print(f"  Contract:     {_fmt_opt(inv.contract_name)}")
    cv = detail.get("contract_version")
    if cv is not None:
        console.print(f"  Contract version: {cv.contract_version_id}")
        console.print(f"  Contract hash:    {cv.contract_hash}")
    console.print(f"  Status:       {_status_cell(inv.status)}")
    console.print(f"  Started at:   {started}")
    console.print(f"  Duration:     {_fmt_opt(inv.duration_ms, '{}ms')}")
    console.print(f"  Request ID:   {_fmt_opt(inv.request_id)}")
    console.print(f"  Trace ID:     {_fmt_opt(inv.trace_id)}")

    # Artifacts (request / response content)
    artifacts = {a.artifact_id: a for a in detail.get("artifacts", [])}

    def _print_artifact(label: str, artifact_id: Optional[str]) -> None:
        if not artifact_id or artifact_id not in artifacts:
            return
        art = artifacts[artifact_id]
        console.print(f"\n[bold]{label}[/bold] ({art.content_type})")
        if art.redacted:
            console.print("  [dim](redacted)[/dim]")
        elif art.text_content:
            console.print(f"  {art.text_content[:500]}")
        elif art.json_content:
            console.print(f"  {art.json_content[:500]}")
        else:
            console.print(f"  [dim]blob: {_fmt_opt(art.blob_path)}[/dim]")

    _print_artifact("Request", inv.request_artifact_id)
    _print_artifact("Response", inv.response_artifact_id)
    _print_artifact("Retrieval", inv.retrieval_artifact_id)
    if inv.metadata_json:
        import json as _json
        try:
            _meta = _json.loads(inv.metadata_json)
        except ValueError:
            _meta = {}
        _print_artifact("Reasoning", _meta.get("reasoning_artifact_id"))
        if _meta.get("error"):
            console.print(f"\n[bold]Target error[/bold]\n  {_meta['error']}")

    # Evaluator results
    er_list = detail.get("evaluator_results", [])
    if er_list:
        er_table = Table(title="Evaluator Results", show_lines=False)
        er_table.add_column("Evaluator", style="magenta")
        er_table.add_column("Mode")
        er_table.add_column("Score", justify="right")
        er_table.add_column("Pass", justify="center")
        er_table.add_column("Reason")
        for er in er_list:
            pass_cell = "[green]✓[/green]" if er.passed else "[red]✗[/red]"
            er_table.add_row(
                er.evaluator,
                er.mode or _NA,
                f"{er.score_value:.4f}" if er.score_value is not None else _NA,
                pass_cell,
                er.reason or "",
            )
        console.print(er_table)

    # Tool calls
    tc_list = detail.get("tool_calls", [])
    if tc_list:
        tc_table = Table(title="Tool Calls", show_lines=False)
        tc_table.add_column("#", justify="right")
        tc_table.add_column("Tool", style="cyan")
        tc_table.add_column("Status", justify="center")
        tc_table.add_column("Duration", justify="right")
        tc_table.add_column("Error")
        for tc in tc_list:
            dur = f"{tc.duration_ms}ms" if tc.duration_ms is not None else _NA
            tc_table.add_row(
                str(tc.step_index),
                tc.tool_name,
                _status_cell(tc.status),
                dur,
                tc.error_text or "",
            )
        console.print(tc_table)

    # Usage records
    ur_list = detail.get("usage_records", [])
    if ur_list:
        ur_table = Table(title="Usage", show_lines=False)
        ur_table.add_column("Scope")
        ur_table.add_column("Model")
        ur_table.add_column("Prompt", justify="right")
        ur_table.add_column("Completion", justify="right")
        ur_table.add_column("Total", justify="right")
        ur_table.add_column("Cost (USD)", justify="right")
        for ur in ur_list:
            cost = f"${ur.estimated_cost_usd:.6f}" if ur.estimated_cost_usd is not None else _NA
            ur_table.add_row(
                ur.scope or _NA,
                ur.model or _NA,
                str(ur.prompt_tokens or 0),
                str(ur.completion_tokens or 0),
                str(ur.total_tokens or 0),
                cost,
            )
        console.print(ur_table)


# ---------------------------------------------------------------------------
# eva compare
# ---------------------------------------------------------------------------

compare_app = typer.Typer(help="Compare two runs side-by-side.")


@compare_app.callback(invoke_without_command=True)
def compare(
    left: str = typer.Option(..., "--left", help="Left (baseline) run ID."),
    right: str = typer.Option(..., "--right", help="Right (new) run ID."),
    db: Optional[str] = typer.Option(None, "--db", help="Path to SQLite DB file."),
    since: Optional[str] = typer.Option(
        None, "--since",
        help="Also compare accuracy on cases whose metadata.added is on/after "
        "this ISO date (YYYY-MM-DD).",
    ),
) -> None:
    """Side-by-side diff of two runs: model, pass rate per evaluator and per category, cost, latency."""
    from core.categories import UNCATEGORISED
    from core.query import compare_runs

    since_date = _parse_since_or_exit(since)
    storage = _storage(db)
    result = compare_runs(storage, left, right, since=since_date)

    if "error" in result:
        console.print(f"[red]Error:[/red] {result['error']}")
        raise typer.Exit(1)

    lr = result["left"]
    rr = result["right"]
    ls = result["left_stats"]
    rs = result["right_stats"]

    # Summary header
    console.print(f"\n[bold]Compare:[/bold] [cyan]{lr.run_id}[/cyan]  vs  [cyan]{rr.run_id}[/cyan]")

    summary = Table(show_header=True, show_lines=False, title="Summary")
    summary.add_column("Metric")
    summary.add_column("Left", justify="right")
    summary.add_column("Right", justify="right")
    summary.add_column("Diff", justify="right")

    # Models
    l_models = ", ".join(sorted(ls["models"].keys())) or _NA
    r_models = ", ".join(sorted(rs["models"].keys())) or _NA
    summary.add_row("Model(s)", l_models, r_models, "")

    # Invocations
    summary.add_row(
        "Invocations",
        str(ls["invocation_count"]),
        str(rs["invocation_count"]),
        _diff_int(ls["invocation_count"], rs["invocation_count"]),
    )

    # Total cost: "unknown" when nothing was priced; no diff unless both sides are fully priced
    cost_diff = result["cost_diff_usd"]
    cost_diff_str = (
        _colorize_diff(f"${cost_diff:+.6f}", cost_diff, lower_is_better=True)
        if cost_diff is not None
        else _NA
    )
    summary.add_row(
        "Total cost (USD)",
        _cost_text(ls["total_cost_usd"], ls["priced_records"], ls["unpriced_records"]),
        _cost_text(rs["total_cost_usd"], rs["priced_records"], rs["unpriced_records"]),
        cost_diff_str,
    )

    # Model latency / tokens (agent-scope usage; chat targets only)
    summary.add_row(
        "Avg model latency",
        _fmt_opt(ls.get("avg_latency_ms"), "{:.0f}ms"),
        _fmt_opt(rs.get("avg_latency_ms"), "{:.0f}ms"),
        (
            _colorize_diff(
                f"{rs['avg_latency_ms'] - ls['avg_latency_ms']:+.0f}ms",
                rs["avg_latency_ms"] - ls["avg_latency_ms"],
                lower_is_better=True,
            )
            if ls.get("avg_latency_ms") is not None
            and rs.get("avg_latency_ms") is not None
            else ""
        ),
    )
    for key, label in (
        ("prompt_tokens", "Prompt tokens"),
        ("completion_tokens", "Completion tokens"),
    ):
        lv, rv = ls.get(key, 0), rs.get(key, 0)
        summary.add_row(label, f"{lv:,}", f"{rv:,}", f"{rv - lv:+,}")

    console.print(summary)

    # Per-evaluator pass rate
    ev_diffs = result["evaluator_diffs"]
    if ev_diffs:
        ev_table = Table(title="Per-Evaluator Pass Rate", show_lines=False)
        ev_table.add_column("Evaluator", style="magenta")
        ev_table.add_column("Left %", justify="right")
        ev_table.add_column("Right %", justify="right")
        ev_table.add_column("Diff", justify="right")

        for ev, d in sorted(ev_diffs.items()):
            l_pr = d["left_pass_rate"]
            r_pr = d["right_pass_rate"]
            pr_diff = d["pass_rate_diff"]

            l_str = f"{l_pr*100:.1f}%" if l_pr is not None else _NA
            r_str = f"{r_pr*100:.1f}%" if r_pr is not None else _NA
            diff_str = (
                _colorize_diff(f"{pr_diff*100:+.1f}%", pr_diff, lower_is_better=False)
                if pr_diff is not None else _NA
            )
            ev_table.add_row(ev, l_str, r_str, diff_str)

        console.print(ev_table)

    cat_diffs = result["category_diffs"]
    if any(c != UNCATEGORISED for c in cat_diffs):
        cat_table = Table(title="Per-Category Pass Rate", show_lines=False)
        cat_table.add_column("Category", style="magenta")
        cat_table.add_column("Left", justify="right")
        cat_table.add_column("Right", justify="right")
        cat_table.add_column("Diff", justify="right")
        for cat, d in cat_diffs.items():
            pr_diff = d["pass_rate_diff"]
            cat_table.add_row(
                cat,
                _fmt_ratio(d["left"]),
                _fmt_ratio(d["right"]),
                (
                    _colorize_diff(f"{pr_diff*100:+.1f}%", pr_diff, lower_is_better=False)
                    if pr_diff is not None else _NA
                ),
            )
        console.print(cat_table)

    sd = result["since_diff"]
    if sd is not None:
        ls_, rs_ = sd["left"], sd["right"]
        console.print(
            f"Since {ls_.since}: left {ls_.passed}/{ls_.total} "
            f"({ls_.excluded} without added date excluded), "
            f"right {rs_.passed}/{rs_.total} "
            f"({rs_.excluded} without added date excluded)"
        )


def _fmt_ratio(score: Optional[dict]) -> str:
    if not score:
        return _NA
    return f"{score['passed']}/{score['total']}"


def _diff_int(a: int, b: int) -> str:
    d = b - a
    return f"{d:+d}"


def _colorize_diff(text: str, val: float, lower_is_better: bool) -> str:
    if val > 0:
        color = "red" if lower_is_better else "green"
    elif val < 0:
        color = "green" if lower_is_better else "red"
    else:
        return f"[dim]{text}[/dim]"
    return f"[{color}]{text}[/{color}]"


# ---------------------------------------------------------------------------
# eva failures list
# ---------------------------------------------------------------------------

@failures_app.command("list")
def failures_list(
    evaluator: Optional[str] = typer.Option(None, "--evaluator", help="Filter by evaluator name."),
    model: Optional[str] = typer.Option(None, "--model", help="Filter by model."),
    contract: Optional[str] = typer.Option(None, "--contract", help="Filter by contract name."),
    dataset: Optional[str] = typer.Option(None, "--dataset", help="Filter by dataset."),
    limit: int = typer.Option(50, "--limit", help="Max rows."),
    db: Optional[str] = typer.Option(None, "--db", help="Path to SQLite DB file."),
) -> None:
    """List failed invocations with failure reason."""
    from core.query import list_failures

    storage = _storage(db)
    failures = list_failures(
        storage,
        evaluator=evaluator,
        model=model,
        contract_name=contract,
        dataset=dataset,
        limit=limit,
    )

    if not failures:
        console.print("[green]No failures found.[/green]")
        raise typer.Exit(0)

    table = Table(title=f"Failures ({len(failures)})", show_lines=False)
    table.add_column("Invocation ID", style="cyan", no_wrap=True)
    table.add_column("Dataset")
    table.add_column("Model")
    table.add_column("Evaluator", style="magenta")
    table.add_column("Score", justify="right")
    table.add_column("Reason")

    for row in failures:
        inv = row["invocation"]
        er = row["evaluator_result"]
        inv_id = inv.invocation_id if inv else _NA
        ds = _fmt_opt(inv.dataset if inv else None)
        mdl = _fmt_opt(inv.model if inv else None)
        score = f"{er.score_value:.4f}" if er.score_value is not None else _NA
        table.add_row(inv_id, ds, mdl, er.evaluator, score, er.reason or "")

    console.print(table)


# ---------------------------------------------------------------------------
# eva usage report
# ---------------------------------------------------------------------------

def _cost_text(cost: float, priced: int, unpriced: int, width: int = 0) -> str:
    """A cost cell: "unknown" when no record could be priced, "$X + N unpriced" for a mix."""
    if unpriced and not priced:
        return "unknown".rjust(width)
    text = f"${cost:>{max(width - 1, 0)}.6f}"
    return f"{text} + {unpriced} unpriced" if unpriced else text


def _cost_cell(stats: dict, width: int = 0) -> str:
    """Cost for a usage-report row."""
    return _cost_text(
        stats["estimated_cost_usd"],
        int(stats["priced_records"]),
        int(stats["unpriced_records"]),
        width,
    )


@usage_app.command("report")
def usage_report(
    dataset: Optional[str] = typer.Option(None, "--dataset", help="Filter by dataset."),
    target: Optional[str] = typer.Option(None, "--target", help="Filter by target URL."),
    db: Optional[str] = typer.Option(None, "--db", help="Path to SQLite DB file."),
) -> None:
    """Token totals and cost breakdown by model."""
    from core.query import usage_report as q_usage_report

    storage = _storage(db)
    report = q_usage_report(storage, dataset=dataset, target=target)

    totals = report["totals"]
    by_model = report["by_model"]
    by_scope = report.get("by_scope", {})
    inv_count = report["invocation_count"]

    console.print(f"\n[bold]Usage Report[/bold]  ({inv_count} invocations)")
    if dataset:
        console.print(f"  Dataset: {dataset}")
    if target:
        console.print(f"  Target:  {target}")

    # Totals summary
    console.print(f"\n  Prompt tokens:     {int(totals['prompt_tokens']):>12,}")
    console.print(f"  Completion tokens: {int(totals['completion_tokens']):>12,}")
    console.print(f"  Total tokens:      {int(totals['total_tokens']):>12,}")
    console.print(f"  Est. cost (USD):   {_cost_cell(totals, width=13)}")

    if by_model:
        model_table = Table(title="Breakdown by Model", show_lines=False)
        model_table.add_column("Model", style="cyan")
        model_table.add_column("Prompt", justify="right")
        model_table.add_column("Completion", justify="right")
        model_table.add_column("Total", justify="right")
        model_table.add_column("Cost (USD)", justify="right")

        for mdl, stats in sorted(by_model.items()):
            model_table.add_row(
                mdl or _NA,
                f"{int(stats['prompt_tokens']):,}",
                f"{int(stats['completion_tokens']):,}",
                f"{int(stats['total_tokens']):,}",
                _cost_cell(stats),
            )

        console.print(model_table)

    if by_scope:
        scope_table = Table(title="Breakdown by Scope", show_lines=False)
        scope_table.add_column("Scope", style="magenta")
        scope_table.add_column("Prompt", justify="right")
        scope_table.add_column("Completion", justify="right")
        scope_table.add_column("Total", justify="right")
        scope_table.add_column("Cost (USD)", justify="right")

        for scope, stats in sorted(by_scope.items()):
            scope_table.add_row(
                scope or _NA,
                f"{int(stats['prompt_tokens']):,}",
                f"{int(stats['completion_tokens']):,}",
                f"{int(stats['total_tokens']):,}",
                _cost_cell(stats),
            )

        console.print(scope_table)


# ---------------------------------------------------------------------------
# eva store prune
# ---------------------------------------------------------------------------

@store_app.command("prune")
def store_prune(
    older_than_days: Optional[int] = typer.Option(
        None, "--older-than-days",
        help="Delete data older than this many days "
        "(default: observability.retention_ttl_days in eva.yaml).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Count what would be deleted; delete nothing."
    ),
    db: Optional[str] = typer.Option(None, "--db", help="Path to SQLite DB file."),
    fmt: str = typer.Option(
        "text", "--format", help="Output: 'text' (default) or 'json'."
    ),
) -> None:
    """Delete invocations, runs and their artifacts older than the TTL."""
    from pathlib import Path

    from core.config import find_and_load_config
    from core.retention import TABLES, prune_store

    _check_format(fmt)
    try:
        cfg = find_and_load_config()
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise typer.Exit(2)
    days = older_than_days if older_than_days is not None else cfg.observability.retention_ttl_days
    if days <= 0:
        err_console.print(
            "[red]Error:[/red] no age given: pass --older-than-days N (N > 0) "
            "or set observability.retention_ttl_days in eva.yaml"
        )
        raise typer.Exit(2)
    path = Path(db or ".eva/state.db")
    if not path.is_file():
        err_console.print(f"[red]Error:[/red] database not found: {path}")
        raise typer.Exit(1)

    result = prune_store(_storage(db), days, dry_run=dry_run)
    counts = result["counts"]
    if fmt == "json":
        _emit_json({
            "dry_run": dry_run,
            "older_than_days": days,
            "cutoff": result["cutoff"],
            "counts": counts,
        })
        raise typer.Exit(0)

    verb = "Would delete" if dry_run else "Deleted"
    table = Table(title=f"{verb} (older than {days} days, before {result['cutoff']})")
    table.add_column("Table")
    table.add_column("Rows", justify="right")
    for name in TABLES:
        table.add_row(name, str(counts[name]))
    console.print(table)
