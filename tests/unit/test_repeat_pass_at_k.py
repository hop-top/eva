"""Repeated dataset runs (--repeat / --k) with pass@k and pass^k aggregation."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from core import storage_schema
from core.categories import CaseOutcome, pass_at_1, pass_at_k, pass_pow_k
from core.chat_targets import TargetError
from core.dataset import Dataset
from core.models import Invocation, Result, Run, Score
from core.plugins import make_manager
from core.query import list_invocations
from core.runner import Runner
from core.storage import SqliteStorage


# ---------------------------------------------------------------------------
# Combinatorics helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("n", "c", "expected"),
    [
        (0, 0, None),
        (-1, 0, None),
        (3, 0, 0.0),
        (3, 1, 1 / 3),
        (3, 2, 2 / 3),
        (3, 3, 1.0),
    ],
)
def test_pass_at_1(n: int, c: int, expected: float | None) -> None:
    got = pass_at_1(n, c)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected)


@pytest.mark.parametrize(
    ("n", "c", "k", "expected"),
    [
        # n=3, c=0..3, k=1..3
        (3, 0, 1, 0.0),
        (3, 0, 2, 0.0),
        (3, 0, 3, 0.0),
        (3, 1, 1, 1 / 3),
        (3, 1, 2, 2 / 3),
        (3, 1, 3, 1.0),
        (3, 2, 1, 2 / 3),
        (3, 2, 2, 1.0),
        (3, 2, 3, 1.0),
        (3, 3, 1, 1.0),
        (3, 3, 2, 1.0),
        (3, 3, 3, 1.0),
        # larger sample
        (5, 3, 2, 0.9),
        # invalid / out-of-range
        (3, 2, 4, None),
        (2, 1, 3, None),
        (3, 2, 0, None),
        (0, 0, 1, None),
    ],
)
def test_pass_at_k(n: int, c: int, k: int, expected: float | None) -> None:
    got = pass_at_k(n, c, k)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected)


@pytest.mark.parametrize(
    ("n", "c", "k", "expected"),
    [
        # n=3, c=0..3, k=1..3
        (3, 0, 1, 0.0),
        (3, 0, 2, 0.0),
        (3, 0, 3, 0.0),
        (3, 1, 1, 1 / 3),
        (3, 1, 2, 0.0),
        (3, 1, 3, 0.0),
        (3, 2, 1, 2 / 3),
        (3, 2, 2, 1 / 3),
        (3, 2, 3, 0.0),
        (3, 3, 1, 1.0),
        (3, 3, 2, 1.0),
        (3, 3, 3, 1.0),
        # larger sample
        (5, 3, 2, 0.3),
        # invalid / out-of-range
        (3, 2, 4, None),
        (2, 1, 3, None),
        (3, 2, 0, None),
        (0, 0, 1, None),
    ],
)
def test_pass_pow_k(n: int, c: int, k: int, expected: float | None) -> None:
    got = pass_pow_k(n, c, k)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Runner repeat execution & aggregation
# ---------------------------------------------------------------------------


def _dataset(tests: list[dict], name: str = "rep-suite") -> Dataset:
    return Dataset(
        name=name,
        target="http://fake/agent",
        evaluators=[{"name": "exact_match", "mode": "binary"}],
        tests=tests,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repeat", "k"),
    [(0, None), (-1, None), (2, 0), (2, -1), (2, 3)],
)
async def test_runner_rejects_invalid_repeat_and_k(repeat: int, k: int | None) -> None:
    async def agent(prompt: str, target: str) -> str:
        return "ok"

    ds = _dataset([{"id": "c1", "input": "q1", "expected_output": "ok"}])
    runner = Runner(pm=make_manager(), call_agent=agent)
    with pytest.raises(ValueError):
        await runner.execute(ds, repeat=repeat, k=k)


@pytest.mark.asyncio
async def test_runner_repeat_flaky_and_solid_cases(tmp_path: Path) -> None:
    storage = SqliteStorage(f"sqlite:///{tmp_path}/state.db")
    seen: dict[str, int] = {}

    async def flaky_agent(prompt: str, target: str) -> str:
        idx = seen.get(prompt, 0)
        seen[prompt] = idx + 1
        if prompt == "q-flaky":
            return "ok" if idx < 2 else "wrong"
        return "ok"

    ds = _dataset([
        {"id": "flaky", "input": "q-flaky", "expected_output": "ok", "metadata": {"category": "catA"}},
        {"id": "solid", "input": "q-solid", "expected_output": "ok", "metadata": {"category": "catA"}},
    ])
    done_ticks = 0

    def on_done() -> None:
        nonlocal done_ticks
        done_ticks += 1

    runner = Runner(pm=make_manager(), call_agent=flaky_agent, storage=storage, concurrency="sequential")
    run = await runner.execute(ds, on_test_done=on_done, repeat=3, k=2)
    storage.save_run(run)

    assert done_ticks == 6
    assert run.repeat == 3
    assert run.k == 2
    assert run.passed is False

    by_id = {c.test_id: c for c in run.cases}
    flaky = by_id["flaky"]
    assert flaky.scored is True
    assert flaky.passed is False
    assert flaky.attempts == 3
    assert flaky.passed_attempts == 2
    assert flaky.pass_at_1 == pytest.approx(2 / 3)
    assert flaky.pass_at_k == pytest.approx(1.0)
    assert flaky.pass_pow_k == pytest.approx(1 / 3)

    solid = by_id["solid"]
    assert solid.scored is True
    assert solid.passed is True
    assert solid.attempts == 3
    assert solid.passed_attempts == 3
    assert solid.pass_at_1 == pytest.approx(1.0)
    assert solid.pass_at_k == pytest.approx(1.0)
    assert solid.pass_pow_k == pytest.approx(1.0)

    assert run.pass_at_1 == pytest.approx((2 / 3 + 1.0) / 2)
    assert run.pass_at_k == pytest.approx((1.0 + 1.0) / 2)
    assert run.pass_pow_k == pytest.approx((1 / 3 + 1.0) / 2)

    # Attempt indices on Result objects
    flaky_results = [r for r in run.results if r.test_id == "flaky"]
    assert [r.attempt_index for r in flaky_results] == [0, 1, 2]

    # Persisted Invocations carry attempt_index 0..2 with distinct invocation_ids
    invs = list_invocations(storage, run_id=run.run_id, limit=50)
    flaky_invs = sorted([i for i in invs if i.test_id == "flaky"], key=lambda i: i.attempt_index)
    assert [i.attempt_index for i in flaky_invs] == [0, 1, 2]
    assert len({i.invocation_id for i in flaky_invs}) == 3

    # Persisted Run round-trips repeat/k/pass@k fields
    reloaded = storage.get_run(run.run_id)
    assert reloaded is not None
    assert reloaded.repeat == 3
    assert reloaded.k == 2
    assert reloaded.pass_at_1 == pytest.approx(run.pass_at_1)
    assert reloaded.pass_at_k == pytest.approx(run.pass_at_k)
    assert reloaded.pass_pow_k == pytest.approx(run.pass_pow_k)

    # CaseResultStore holds one aggregate record per case with no key collision
    case_records = {r.case: r for r in storage.get_case_results(ds.name, ds.result_target_id)}
    assert set(case_records) == {"flaky", "solid"}
    assert case_records["flaky"].passed is False
    assert case_records["solid"].passed is True


@pytest.mark.asyncio
async def test_runner_repeat_defaults_k_to_repeat_and_concurrent_mode() -> None:
    async def agent(prompt: str, target: str) -> str:
        return "ok"

    ds = _dataset([
        {"id": "c1", "input": "q1", "expected_output": "ok"},
        {"id": "c2", "input": "q2", "expected_output": "ok"},
    ])
    runner = Runner(pm=make_manager(), call_agent=agent, concurrency="semaphore", max_workers=4)
    run = await runner.execute(ds, repeat=3)
    assert run.repeat == 3
    assert run.k == 3
    assert run.passed is True
    assert run.pass_at_1 == pytest.approx(1.0)
    assert run.pass_at_k == pytest.approx(1.0)
    assert run.pass_pow_k == pytest.approx(1.0)
    for cid in ("c1", "c2"):
        assert sorted(r.attempt_index for r in run.results if r.test_id == cid) == [0, 1, 2]


@pytest.mark.asyncio
async def test_runner_target_errors_count_as_failed_attempts(tmp_path: Path) -> None:
    storage = SqliteStorage(f"sqlite:///{tmp_path}/state.db")
    seen: dict[str, int] = {}

    async def erroring_agent(prompt: str, target: str) -> str:
        idx = seen.get(prompt, 0)
        seen[prompt] = idx + 1
        if prompt == "q-partial-err" and idx == 1:
            raise TargetError("HTTP 500: upstream boom")
        if prompt == "q-all-err":
            raise TargetError("HTTP 503: down")
        return "ok"

    ds = _dataset([
        {"id": "partial-err", "input": "q-partial-err", "expected_output": "ok"},
        {"id": "all-err", "input": "q-all-err", "expected_output": "ok"},
    ])
    runner = Runner(pm=make_manager(), call_agent=erroring_agent, storage=storage, concurrency="sequential")
    run = await runner.execute(ds, repeat=3, k=2)

    by_id = {c.test_id: c for c in run.cases}
    partial = by_id["partial-err"]
    assert partial.attempts == 3
    assert partial.passed_attempts == 2
    assert partial.scored is True
    assert partial.passed is False
    assert partial.pass_at_1 == pytest.approx(2 / 3)
    assert partial.pass_at_k == pytest.approx(1.0)
    assert partial.pass_pow_k == pytest.approx(1 / 3)

    all_err = by_id["all-err"]
    assert all_err.attempts == 3
    assert all_err.passed_attempts == 0
    assert all_err.scored is True
    assert all_err.passed is False
    assert all_err.pass_at_1 == pytest.approx(0.0)
    assert all_err.pass_at_k == pytest.approx(0.0)
    assert all_err.pass_pow_k == pytest.approx(0.0)

    assert run.pass_at_1 == pytest.approx((2 / 3 + 0.0) / 2)
    assert run.pass_at_k == pytest.approx((1.0 + 0.0) / 2)
    assert run.pass_pow_k == pytest.approx((1 / 3 + 0.0) / 2)

    # CaseResultStore records partial-err (passed=False) and skips all-err
    case_records = {r.case: r for r in storage.get_case_results(ds.name, ds.result_target_id)}
    assert set(case_records) == {"partial-err"}
    assert case_records["partial-err"].passed is False


@pytest.mark.asyncio
async def test_runner_unscored_cases_excluded_from_pass_at_k_averages(tmp_path: Path) -> None:
    storage = SqliteStorage(f"sqlite:///{tmp_path}/state.db")

    async def agent(prompt: str, target: str) -> str:
        return "ok"

    ds = _dataset([
        {"id": "scored-pass", "input": "q1", "expected_output": "ok"},
        {"id": "unscored", "input": "q2"},  # exact_match returns None without expected_output
    ])
    runner = Runner(pm=make_manager(), call_agent=agent, storage=storage)
    run = await runner.execute(ds, repeat=3, k=2)

    by_id = {c.test_id: c for c in run.cases}
    assert by_id["unscored"].scored is False
    assert by_id["unscored"].passed is False
    assert by_id["unscored"].pass_at_1 is None
    assert by_id["unscored"].pass_at_k is None
    assert by_id["unscored"].pass_pow_k is None

    assert run.pass_at_1 == pytest.approx(1.0)
    assert run.pass_at_k == pytest.approx(1.0)
    assert run.pass_pow_k == pytest.approx(1.0)

    # CaseResultStore skips unscored case
    case_records = {r.case: r for r in storage.get_case_results(ds.name, ds.result_target_id)}
    assert set(case_records) == {"scored-pass"}


def test_aggregate_repeat_outcomes_reusable_helper() -> None:
    attempts = [
        [
            CaseOutcome(test_id="a", category="c1", scored=True, passed=True),
            CaseOutcome(test_id="a", category="c1", scored=True, passed=False),
            CaseOutcome(test_id="a", category="c1", scored=True, passed=True),
        ],
        [
            CaseOutcome(test_id="b", category="c2", scored=False, passed=False),
            CaseOutcome(test_id="b", category="c2", scored=False, passed=False),
            CaseOutcome(test_id="b", category="c2", scored=False, passed=False),
        ],
    ]
    cases, p1, pk, ppk = Runner._aggregate_repeat_outcomes(attempts, k=2)
    assert len(cases) == 2
    assert cases[0].attempts == 3
    assert cases[0].passed_attempts == 2
    assert cases[0].pass_at_1 == pytest.approx(2 / 3)
    assert cases[0].pass_at_k == pytest.approx(1.0)
    assert cases[0].pass_pow_k == pytest.approx(1 / 3)
    assert cases[1].scored is False
    assert p1 == pytest.approx(2 / 3)
    assert pk == pytest.approx(1.0)
    assert ppk == pytest.approx(1 / 3)


# ---------------------------------------------------------------------------
# Storage schema migration (1.1.0 -> 1.2.0) & attempt_index persistence
# ---------------------------------------------------------------------------


V1_1_0_DDL = """
CREATE TABLE runrecord (
    run_id VARCHAR NOT NULL,
    dataset VARCHAR NOT NULL,
    target VARCHAR NOT NULL,
    started_at DATETIME NOT NULL,
    duration_ms INTEGER NOT NULL,
    passed BOOLEAN NOT NULL,
    results_json VARCHAR NOT NULL,
    skipped_json VARCHAR,
    PRIMARY KEY (run_id)
);
CREATE TABLE invocationrecord (
    invocation_id VARCHAR NOT NULL,
    run_id VARCHAR,
    source VARCHAR NOT NULL,
    dataset VARCHAR,
    test_id VARCHAR,
    target VARCHAR NOT NULL,
    provider VARCHAR,
    model VARCHAR,
    model_version VARCHAR,
    contract_name VARCHAR,
    request_id VARCHAR,
    trace_id VARCHAR,
    started_at DATETIME NOT NULL,
    duration_ms INTEGER,
    status VARCHAR NOT NULL,
    request_artifact_id VARCHAR,
    response_artifact_id VARCHAR,
    retrieval_artifact_id VARCHAR,
    metadata_json VARCHAR,
    PRIMARY KEY (invocation_id)
);
"""


def _table_columns(db_path: Path, table: str) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_storage_schema_upgrade_from_v1_1_0_adds_attempt_index_and_run_repeat_columns(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / ".eva" / "state.db"
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(V1_1_0_DDL)
        conn.execute(
            "INSERT INTO runrecord VALUES (?,?,?,?,?,?,?,?)",
            (
                "legacy-run",
                "ds",
                "http://t",
                "2026-01-01 00:00:00.000000",
                10,
                1,
                json.dumps([]),
                json.dumps(["judge: skipped"]),
            ),
        )
        conn.execute(
            "INSERT INTO invocationrecord VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "legacy-inv",
                "legacy-run",
                "offline_run",
                "ds",
                "c1",
                "http://t",
                None,
                None,
                None,
                None,
                None,
                None,
                "2026-01-01 00:00:00.000000",
                5,
                "pass",
                None,
                None,
                None,
                None,
            ),
        )

    assert "attempt_index" not in _table_columns(db_path, "invocationrecord")
    assert "repeat" not in _table_columns(db_path, "runrecord")

    storage = SqliteStorage(f"sqlite:///{db_path}")

    assert "attempt_index" in _table_columns(db_path, "invocationrecord")
    run_cols = _table_columns(db_path, "runrecord")
    assert {"repeat", "k", "pass_at_1", "pass_at_k", "pass_pow_k"} <= run_cols

    version_file = (
        storage_schema.schema_dir(db_path) / storage_schema.SCHEMA / "version"
    )
    assert version_file.read_text() == storage_schema.SCHEMA_VERSION

    # Legacy rows read cleanly with sensible defaults
    old_run = storage.get_run("legacy-run")
    assert old_run is not None
    assert old_run.skipped == ["judge: skipped"]
    assert old_run.repeat == 1
    assert old_run.k == 1
    assert old_run.pass_at_1 is None
    assert old_run.pass_at_k is None
    assert old_run.pass_pow_k is None

    old_inv = storage.get_invocation("legacy-inv")
    assert old_inv is not None
    assert old_inv.attempt_index == 0

    # New repeat run + invocation with attempt_index persist cleanly
    now = datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc)
    new_run = Run(
        run_id="repeat-run",
        dataset="ds",
        target="http://t",
        started_at=now,
        duration_ms=50,
        passed=False,
        repeat=3,
        k=2,
        pass_at_1=2 / 3,
        pass_at_k=1.0,
        pass_pow_k=1 / 3,
        results=[
            Result(
                test_id="c1",
                evaluator="exact_match",
                score=Score(value=1.0),
                mode="binary",
                duration_ms=5,
                attempt_index=2,
            )
        ],
    )
    storage.save_run(new_run)
    storage.save_invocation(
        Invocation(
            invocation_id="rep-inv-2",
            run_id="repeat-run",
            source="offline_run",
            dataset="ds",
            test_id="c1",
            target="http://t",
            started_at=now,
            duration_ms=5,
            status="pass",
            attempt_index=2,
        ),
        evaluator_results=[],
        artifacts=[],
    )

    reopened = SqliteStorage(f"sqlite:///{db_path}")
    got_run = reopened.get_run("repeat-run")
    assert got_run is not None
    assert got_run.repeat == 3
    assert got_run.k == 2
    assert got_run.pass_at_1 == pytest.approx(2 / 3)
    assert got_run.pass_at_k == pytest.approx(1.0)
    assert got_run.pass_pow_k == pytest.approx(1 / 3)
    assert got_run.results[0].attempt_index == 2

    got_inv = reopened.get_invocation("rep-inv-2")
    assert got_inv is not None
    assert got_inv.attempt_index == 2


# ---------------------------------------------------------------------------
# CLI flags & output
# ---------------------------------------------------------------------------


def _write_dataset(tmp_path: Path) -> Path:
    ds_file = tmp_path / "suite.yaml"
    ds_file.write_text(
        "name: cli-rep\n"
        "target: http://fake/agent\n"
        "evaluators:\n"
        "  - name: exact_match\n"
        "    mode: binary\n"
        "tests:\n"
        "  - id: c1\n"
        "    input: q1\n"
        "    expected_output: ok\n"
    )
    return ds_file


def test_cli_rejects_k_greater_than_repeat(tmp_path: Path) -> None:
    from cli.main import app

    ds_file = _write_dataset(tmp_path)
    res = CliRunner().invoke(
        app, ["run", "--dataset", str(ds_file), "--repeat", "2", "--k", "3", "--no-tui"]
    )
    assert res.exit_code == 2


@pytest.mark.parametrize(
    "extra",
    [
        ["--repeat", "0"],
        ["--repeat", "-1"],
        ["--repeat", "2", "--k", "0"],
        ["--k", "2"],
    ],
)
def test_cli_rejects_invalid_repeat_k_values(tmp_path: Path, extra: list[str]) -> None:
    from cli.main import app

    ds_file = _write_dataset(tmp_path)
    res = CliRunner().invoke(app, ["run", "--dataset", str(ds_file), *extra, "--no-tui"])
    assert res.exit_code == 2


@pytest.mark.parametrize("extra", [["--repeat", "2"], ["--k", "1"]])
def test_cli_rejects_repeat_and_k_in_contract_mode(
    tmp_path: Path, extra: list[str]
) -> None:
    from cli.main import app

    contract = tmp_path / "c.yaml"
    contract.write_text("name: c\nprovider: p\nevaluators: []\n")
    inp = tmp_path / "in.txt"
    inp.write_text("hello")
    res = CliRunner().invoke(
        app, ["run", "--contract", str(contract), "--input", str(inp), *extra]
    )
    assert res.exit_code == 2


def test_cli_repeat_outputs_pass_at_k_text_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli.main import app

    monkeypatch.chdir(tmp_path)
    ds_file = _write_dataset(tmp_path)

    attempts = {"n": 0}

    class _FakeResp:
        def __init__(self, text: str) -> None:
            self.text = text

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict):
            i = attempts["n"]
            attempts["n"] += 1
            return _FakeResp("ok" if i % 3 < 2 else "bad")

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    # Plain text output
    res_txt = CliRunner().invoke(
        app, ["run", "--dataset", str(ds_file), "--repeat", "3", "--k", "2", "--no-tui"]
    )
    assert res_txt.exit_code == 1, res_txt.output
    assert "pass@1" in res_txt.output
    assert "pass@2" in res_txt.output
    assert "pass^2" in res_txt.output

    # JSON output
    attempts["n"] = 0
    res_json = CliRunner().invoke(
        app, ["run", "--dataset", str(ds_file), "--repeat", "3", "--k", "2", "--format", "json"]
    )
    assert res_json.exit_code == 1, res_json.output
    payload = json.loads(res_json.output)
    assert payload["repeat"] == 3
    assert payload["k"] == 2
    assert payload["pass_at_1"] == pytest.approx(2 / 3)
    assert payload["pass_at_k"] == pytest.approx(1.0)
    assert payload["pass_pow_k"] == pytest.approx(1 / 3)
