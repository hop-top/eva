"""Subprocess E2E tests for LLM-judge CLI workflows against local mock servers.

Every request stays on 127.0.0.1: FakeChatServer serves the mock OpenAI-compatible
judge and chat targets, and an in-process HTTP server serves flaky URL targets.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from textwrap import dedent

import pytest

from tests.fake_chat_server import FakeChatServer

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]


def run_eva(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess:
    base = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "COLUMNS": "200",
        "NO_COLOR": "1",
    }
    for key in (
        "EVA_JUDGE_MODEL",
        "EVA_JUDGE_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
    ):
        base.pop(key, None)
    base.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        check=False,
        capture_output=True,
        text=True,
        cwd=cwd,
        env=base,
        input=stdin,
    )


def judge_env(srv: FakeChatServer) -> dict[str, str]:
    return {
        "EVA_JUDGE_MODEL": "openai/mock-judge",
        "EVA_JUDGE_BASE_URL": f"{srv.url}/v1",
        "OPENAI_API_KEY": "test-key",
    }


def _table_row(output: str, first_cell: str) -> list[str]:
    for line in output.splitlines():
        cells = [c.strip() for c in line.split("\u2502") if c.strip()]
        if cells and cells[0] == first_cell:
            return cells[1:]
    raise AssertionError(f"no row for {first_cell!r} in:\n{output}")


class _LocalURLTarget:
    """Lightweight 127.0.0.1 HTTP server for URL-target CLI tests."""

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                body = json.loads(raw or b"{}")
                idx = len(outer.requests)
                outer.requests.append({"path": self.path, "body": body})
                text = outer.responder(idx, body)
                data = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/respond"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------------------------------------------------------------------------
# criteria_judge (contract mode + dataset per-criterion breakdown)
# ---------------------------------------------------------------------------


def test_contract_criteria_judge_batched_verdict_and_tokens(tmp_path: Path):
    contract = tmp_path / "criteria.yaml"
    contract.write_text(
        dedent(
            """
            name: criteria_contract
            provider: noop
            evaluators:
              - name: criteria_judge
                mode: threshold
                min_score: 0.6
                criteria:
                  - id: accuracy
                    criterion: States that Paris is the capital of France.
                    required: true
                  - id: polite
                    criterion: Uses a polite tone.
                    required: false
                  - id: concise
                    criterion: Fits in one short sentence.
                    required: false
            """
        ).lstrip()
    )
    inp = tmp_path / "response.txt"
    inp.write_text(
        "Thank you for asking! The capital of France is Paris, and it has a long history."
    )

    batched_verdict = json.dumps(
        {
            "verdicts": [
                {
                    "id": "accuracy",
                    "reasoning": "Correctly names Paris.",
                    "applicable": True,
                    "score": 0.95,
                },
                {
                    "id": "polite",
                    "reasoning": "Opens with a polite greeting.",
                    "applicable": True,
                    "score": 0.9,
                },
                {
                    "id": "concise",
                    "reasoning": "Includes extra historical commentary.",
                    "applicable": True,
                    "score": 0.2,
                },
            ]
        }
    )

    def reply(_prompt: str) -> dict:
        return {
            "content": batched_verdict,
            "usage": {"prompt_tokens": 42, "completion_tokens": 18, "total_tokens": 60},
        }

    with FakeChatServer(reply) as judge_srv:
        proc = run_eva(
            tmp_path,
            "run",
            "--contract",
            str(contract),
            "--input",
            str(inp),
            "--prompt",
            "What is the capital of France?",
            "--format",
            "json",
            env=judge_env(judge_srv),
        )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(judge_srv.requests) == 1
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["judge_tokens"] == 60
    assert payload["skipped_judge"] == []
    (ev,) = payload["evaluators"]
    assert ev["name"] == "criteria_judge"
    assert ev["passed"] is True
    assert ev["applicable"] is True
    assert ev["score"] == pytest.approx(2 / 3)
    assert "concise" in (ev["reason"] or "")


def test_contract_criteria_judge_required_failure_exits_1(tmp_path: Path):
    contract = tmp_path / "criteria_fail.yaml"
    contract.write_text(
        dedent(
            """
            name: criteria_fail
            provider: noop
            evaluators:
              - name: criteria_judge
                mode: threshold
                min_score: 0.5
                criteria:
                  - id: accuracy
                    criterion: States that Paris is the capital of France.
                    required: true
                  - id: polite
                    criterion: Uses a polite tone.
                    required: false
            """
        ).lstrip()
    )
    inp = tmp_path / "response.txt"
    inp.write_text("Thank you! The capital of France is Lyon.")

    verdict = json.dumps(
        {
            "verdicts": [
                {
                    "id": "accuracy",
                    "reasoning": "Incorrectly named Lyon.",
                    "applicable": True,
                    "score": 0.0,
                },
                {
                    "id": "polite",
                    "reasoning": "Polite tone.",
                    "applicable": True,
                    "score": 0.9,
                },
            ]
        }
    )

    with FakeChatServer(lambda _p: {"content": verdict}) as judge_srv:
        proc = run_eva(
            tmp_path,
            "run",
            "--contract",
            str(contract),
            "--input",
            str(inp),
            "--prompt",
            "What is the capital of France?",
            "--format",
            "json",
            env=judge_env(judge_srv),
        )

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stdout == ""
    payload = json.loads(proc.stderr)
    assert payload["passed"] is False
    assert payload["judge_tokens"] > 0
    (ev,) = payload["evaluators"]
    assert ev["score"] == 0.0
    assert ev["passed"] is False
    assert "accuracy" in (ev["reason"] or "")


def test_dataset_criteria_judge_emits_per_criterion_breakdown(tmp_path: Path):
    verdict = json.dumps(
        {
            "verdicts": [
                {
                    "id": "accuracy",
                    "reasoning": "Matches ground truth.",
                    "applicable": True,
                    "score": 0.95,
                },
                {
                    "id": "tone",
                    "reasoning": "Friendly and clear.",
                    "applicable": True,
                    "score": 0.85,
                },
            ]
        }
    )

    with (
        FakeChatServer(lambda _p: {"content": verdict}) as judge_srv,
        _LocalURLTarget(lambda _i, _b: "Paris is the capital of France.") as agent_srv,
    ):
        ds = tmp_path / "criteria_ds.yaml"
        ds.write_text(
            dedent(
                f"""
                name: criteria_ds
                target: {agent_srv.url}
                evaluators:
                  - name: criteria_judge
                    mode: threshold
                    min_score: 0.8
                    criteria:
                      - id: accuracy
                        criterion: States Paris is the capital of France.
                        required: true
                      - id: tone
                        criterion: Friendly tone.
                        required: false
                tests:
                  - id: c1
                    input: What is the capital of France?
                """
            ).lstrip()
        )
        proc = run_eva(
            tmp_path,
            "run",
            "--dataset",
            str(ds),
            "--format",
            "json",
            env=judge_env(judge_srv),
        )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    (res,) = payload["results"]
    assert res["evaluator"] == "criteria_judge"
    assert res["score"]["value"] == pytest.approx(1.0)
    criteria = res["score"]["metadata"]["criteria"]
    assert [c["id"] for c in criteria] == ["accuracy", "tone"]
    assert all(c["passed"] is True for c in criteria)


# ---------------------------------------------------------------------------
# applicable=false (N/A) in contract mode and dataset mode
# ---------------------------------------------------------------------------


def test_na_verdict_excluded_in_contract_mode(tmp_path: Path):
    contract = tmp_path / "na_contract.yaml"
    contract.write_text(
        dedent(
            """
            name: na_contract
            provider: noop
            evaluators:
              - name: relevance
                mode: threshold
                min_score: 0.9
              - name: contains
                substring: hello
            """
        ).lstrip()
    )
    inp = tmp_path / "in.txt"
    inp.write_text("hello there")

    na_reply = json.dumps(
        {
            "reasoning": "Greeting has no factual query to score.",
            "applicable": False,
            "score": 0.0,
        }
    )

    with FakeChatServer(lambda _p: {"content": na_reply}) as judge_srv:
        proc_json = run_eva(
            tmp_path,
            "run",
            "--contract",
            str(contract),
            "--input",
            str(inp),
            "--prompt",
            "hi",
            "--format",
            "json",
            env=judge_env(judge_srv),
        )
        proc_text = run_eva(
            tmp_path,
            "run",
            "--contract",
            str(contract),
            "--input",
            str(inp),
            "--prompt",
            "hi",
            "--format",
            "text",
            env=judge_env(judge_srv),
        )

    assert proc_json.returncode == 0, proc_json.stdout + proc_json.stderr
    payload = json.loads(proc_json.stdout)
    assert payload["passed"] is True
    assert payload["judge_tokens"] > 0
    rel, cont = payload["evaluators"]
    assert rel["name"] == "relevance" and rel["applicable"] is False and rel["passed"] is True
    assert cont["name"] == "contains" and cont["applicable"] is True and cont["passed"] is True

    assert proc_text.returncode == 0, proc_text.stdout + proc_text.stderr
    assert "[N/A] relevance" in proc_text.stdout
    assert "1/1 evaluators (1 N/A)" in proc_text.stdout


def test_na_verdict_excluded_from_dataset_denominator(tmp_path: Path):
    def judge_reply(prompt: str) -> dict:
        if "GREETING_ONLY" in prompt:
            return {
                "content": json.dumps(
                    {
                        "reasoning": "Not applicable to greeting.",
                        "applicable": False,
                        "score": 0.0,
                    }
                )
            }
        return {
            "content": json.dumps(
                {
                    "reasoning": "Directly answers the question.",
                    "applicable": True,
                    "score": 0.95,
                }
            )
        }

    with (
        FakeChatServer(judge_reply) as judge_srv,
        _LocalURLTarget(lambda _i, _b: "Sure, here is the answer.") as agent_srv,
    ):
        ds = tmp_path / "na_ds.yaml"
        ds.write_text(
            dedent(
                f"""
                name: na_dataset
                target: {agent_srv.url}
                evaluators:
                  - name: relevance
                    mode: threshold
                    min_score: 0.9
                tests:
                  - id: case_na
                    input: GREETING_ONLY
                    metadata:
                      category: support
                  - id: case_scored
                    input: How do I reset my password?
                    metadata:
                      category: support
                """
            ).lstrip()
        )
        proc = run_eva(
            tmp_path,
            "run",
            "--dataset",
            str(ds),
            "--format",
            "json",
            env=judge_env(judge_srv),
        )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    cases_by_id = {c["test_id"]: c for c in payload["cases"]}
    assert cases_by_id["case_na"]["scored"] is False
    assert cases_by_id["case_scored"]["scored"] is True
    assert cases_by_id["case_scored"]["passed"] is True
    assert payload["categories"]["support"] == {"passed": 1, "total": 1}
    assert any("case_na: all evaluators N/A" in note for note in payload["skipped"])


# ---------------------------------------------------------------------------
# --repeat / --k against flaky target (pass@1, pass@k, pass^k)
# ---------------------------------------------------------------------------


def test_repeat_flaky_target_reports_pass_at_k_and_exit_codes(tmp_path: Path):
    replies = ["SUCCESS_1", "FAILURE_2", "SUCCESS_3"]

    with _LocalURLTarget(lambda idx, _b: replies[idx % len(replies)]) as flaky_srv:
        ds = tmp_path / "flaky.yaml"
        ds.write_text(
            dedent(
                f"""
                name: flaky_suite
                target: {flaky_srv.url}
                evaluators:
                  - name: contains
                    substring: SUCCESS
                    mode: binary
                tests:
                  - id: flaky_case
                    input: ping
                """
            ).lstrip()
        )
        proc_flaky = run_eva(
            tmp_path,
            "run",
            "--dataset",
            str(ds),
            "--repeat",
            "3",
            "--k",
            "2",
            "--format",
            "json",
        )
        proc_bad_k = run_eva(
            tmp_path,
            "run",
            "--dataset",
            str(ds),
            "--repeat",
            "3",
            "--k",
            "4",
            "--format",
            "json",
        )

    assert proc_flaky.returncode == 1, proc_flaky.stdout + proc_flaky.stderr
    payload = json.loads(proc_flaky.stdout)
    assert payload["passed"] is False
    assert payload["repeat"] == 3
    assert payload["k"] == 2
    assert payload["pass_at_1"] == pytest.approx(2 / 3)
    assert payload["pass_at_k"] == pytest.approx(1.0)
    assert payload["pass_pow_k"] == pytest.approx(1 / 3)
    assert [r["attempt_index"] for r in payload["results"]] == [0, 1, 2]
    (case_out,) = payload["cases"]
    assert case_out["attempts"] == 3
    assert case_out["passed_attempts"] == 2
    assert case_out["pass_at_1"] == pytest.approx(2 / 3)
    assert case_out["pass_at_k"] == pytest.approx(1.0)
    assert case_out["pass_pow_k"] == pytest.approx(1 / 3)

    assert proc_bad_k.returncode == 2

    with _LocalURLTarget(lambda _idx, _b: "SUCCESS_ALL") as stable_srv:
        ds_stable = tmp_path / "stable.yaml"
        ds_stable.write_text(
            dedent(
                f"""
                name: stable_suite
                target: {stable_srv.url}
                evaluators:
                  - name: contains
                    substring: SUCCESS
                    mode: binary
                tests:
                  - id: stable_case
                    input: ping
                """
            ).lstrip()
        )
        proc_ok = run_eva(
            tmp_path,
            "run",
            "--dataset",
            str(ds_stable),
            "--repeat",
            "3",
            "--k",
            "2",
            "--format",
            "json",
        )

    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    ok_payload = json.loads(proc_ok.stdout)
    assert ok_payload["passed"] is True
    assert ok_payload["pass_at_1"] == pytest.approx(1.0)
    assert ok_payload["pass_at_k"] == pytest.approx(1.0)
    assert ok_payload["pass_pow_k"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# eva usage report scope breakdown (agent + evaluator_judge)
# ---------------------------------------------------------------------------


def test_usage_report_shows_agent_and_evaluator_judge_scopes(tmp_path: Path):
    def agent_reply(_prompt: str) -> dict:
        return {
            "content": "Paris is the capital of France.",
            "usage": {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20},
        }

    def judge_reply(_prompt: str) -> dict:
        return {
            "content": json.dumps(
                {"reasoning": "Relevant and accurate.", "applicable": True, "score": 0.95}
            ),
            "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
        }

    with (
        FakeChatServer(agent_reply) as agent_srv,
        FakeChatServer(judge_reply) as judge_srv,
    ):
        ds = tmp_path / "usage_ds.yaml"
        ds.write_text(
            dedent(
                f"""
                name: usage_judge_suite
                target:
                  provider: openai
                  base_url: {agent_srv.url}/v1
                  model: mock-agent
                evaluators:
                  - name: relevance
                    mode: threshold
                    min_score: 0.7
                tests:
                  - id: u1
                    input: What is the capital of France?
                """
            ).lstrip()
        )
        run_proc = run_eva(
            tmp_path,
            "run",
            "--dataset",
            str(ds),
            "--format",
            "json",
            env=judge_env(judge_srv),
        )
        assert run_proc.returncode == 0, run_proc.stdout + run_proc.stderr

    db_path = tmp_path / ".eva" / "state.db"
    assert db_path.is_file()
    report_proc = run_eva(tmp_path, "usage", "report", "--db", str(db_path))
    assert report_proc.returncode == 0, report_proc.stderr
    assert "Breakdown by Scope" in report_proc.stdout
    agent_row = _table_row(report_proc.stdout, "agent")
    judge_row = _table_row(report_proc.stdout, "evaluator_judge")
    assert agent_row[:3] == ["11", "9", "20"]
    assert judge_row[:3] == ["30", "10", "40"]
