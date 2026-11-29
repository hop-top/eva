"""Subprocess E2E tests for multi-turn CLI evaluation and gateway multi-turn scoring.

Every HTTP call stays local on 127.0.0.1 (FakeChatServer + in-process mock target).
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
import yaml
from httpx import ASGITransport, AsyncClient

from core.llm import LiteLLMAdapter
from core.query import get_invocation_detail, list_invocations
from core.storage import SqliteStorage
from server.app import create_app
from server.contracts.registry import ContractRegistry
from tests.fake_chat_server import FakeChatServer

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]


def run_eva(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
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


class _MockMultiTurnAgent:
    """Local HTTP target that records incoming `messages` and returns JSON."""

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
                payload = outer.responder(idx, body)
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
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
        return f"http://127.0.0.1:{self.port}/chat"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------------------------------------------------------------------------
# Scripted multi-turn conversation replay + transcript persistence
# ---------------------------------------------------------------------------


def test_scripted_multiturn_cli_replay_evaluators_and_transcript(tmp_path: Path):
    def agent_responder(turn_idx: int, body: dict) -> dict:
        if turn_idx == 0:
            return {
                "output": "Hi Alice, order #42 is shipped.",
                "tool_calls": [{"name": "lookup_order", "args": {"order_id": "42"}}],
                "model": "mock-agent",
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            }
        return {
            "output": "Your name is Alice and order #42 is already shipped.",
            "tool_calls": [],
            "model": "mock-agent",
            "usage": {"prompt_tokens": 18, "completion_tokens": 10, "total_tokens": 28},
        }

    def judge_responder(prompt: str) -> dict:
        if "relevant this response is to the current user message" in prompt:
            verdict = {"reasoning": "Directly relevant turn.", "applicable": True, "score": 0.92}
        elif "retained and correctly used information" in prompt:
            verdict = {"reasoning": "Recalled Alice and order #42.", "applicable": True, "score": 0.95}
        elif "persona" in prompt:
            verdict = {"reasoning": "Maintained billing specialist role.", "applicable": True, "score": 0.9}
        elif "used tools" in prompt:
            verdict = {"reasoning": "Called lookup_order as expected.", "applicable": True, "score": 1.0}
        else:
            verdict = {"reasoning": "ok", "applicable": True, "score": 0.9}
        return {
            "content": json.dumps(verdict),
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        }

    with (
        _MockMultiTurnAgent(agent_responder) as agent_srv,
        FakeChatServer(judge_responder) as judge_srv,
    ):
        ds = tmp_path / "conv.yaml"
        ds.write_text(
            dedent(
                f"""
                name: scripted_conv
                target: {agent_srv.url}
                evaluators:
                  - name: turn_relevancy
                    mode: threshold
                    min_score: 0.7
                  - name: knowledge_retention
                    mode: threshold
                    min_score: 0.7
                  - name: role_adherence
                    mode: threshold
                    min_score: 0.7
                    persona: billing specialist
                  - name: tool_correctness
                    mode: threshold
                    min_score: 0.7
                tests:
                  - id: conv-01
                    persona: concise billing specialist
                    expected_tools:
                      - lookup_order
                    turns:
                      - role: user
                        content: "My name is Alice. Please check order #42."
                      - role: user
                        content: "Remind me of my name and order status."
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

    # Verify accumulated conversation history reached the target on every turn
    assert len(agent_srv.requests) == 2
    assert agent_srv.requests[0]["body"]["messages"] == [
        {"role": "user", "content": "My name is Alice. Please check order #42."}
    ]
    assert agent_srv.requests[1]["body"]["messages"] == [
        {"role": "user", "content": "My name is Alice. Please check order #42."},
        {"role": "assistant", "content": "Hi Alice, order #42 is shipped."},
        {"role": "user", "content": "Remind me of my name and order status."},
    ]

    # Per-turn turn_relevancy results + conversation-level results
    turn_rel = [r for r in payload["results"] if r["evaluator"] == "turn_relevancy"]
    assert [r["turn_index"] for r in turn_rel] == [0, 1]
    conv_evs = {
        r["evaluator"]: r for r in payload["results"] if r["evaluator"] != "turn_relevancy"
    }
    assert set(conv_evs) == {"knowledge_retention", "role_adherence", "tool_correctness"}
    assert all(r["turn_index"] is None and r["passed"] is True for r in conv_evs.values())

    # Verify tool_correctness and role_adherence judge prompts received context
    judge_prompts = [r["body"]["messages"][-1]["content"] for r in judge_srv.requests]
    assert any("lookup_order" in p for p in judge_prompts)
    assert any("concise billing specialist" in p for p in judge_prompts)

    # Verify transcript artifact and turn_index rows persisted in SQLite DB
    db_path = tmp_path / ".eva" / "state.db"
    assert db_path.is_file()
    storage = SqliteStorage(db_url=f"sqlite:///{db_path}")
    invs = list_invocations(storage, dataset="scripted_conv")
    assert len(invs) == 1
    assert invs[0].transcript_artifact_id is not None

    detail = get_invocation_detail(storage, invs[0].invocation_id)
    transcript_arts = [a for a in detail["artifacts"] if a.kind == "transcript"]
    assert len(transcript_arts) == 1
    transcript = json.loads(transcript_arts[0].json_content or "[]")
    assert transcript == [
        {"role": "user", "content": "My name is Alice. Please check order #42."},
        {"role": "assistant", "content": "Hi Alice, order #42 is shipped."},
        {"role": "user", "content": "Remind me of my name and order status."},
        {
            "role": "assistant",
            "content": "Your name is Alice and order #42 is already shipped.",
        },
    ]
    assert len(detail["tool_calls"]) == 1
    assert detail["tool_calls"][0].tool_name == "lookup_order"
    assert detail["tool_calls"][0].turn_index == 0
    er_turn_indices = sorted(
        er.turn_index for er in detail["evaluator_results"] if er.evaluator == "turn_relevancy"
    )
    assert er_turn_indices == [0, 1]


# ---------------------------------------------------------------------------
# Goal-driven user simulator + DONE termination + 3 usage scopes
# ---------------------------------------------------------------------------


def test_goal_driven_simulator_terminates_on_done_and_records_three_scopes(tmp_path: Path):
    sim_calls = 0

    def judge_and_sim_reply(prompt: str) -> dict:
        nonlocal sim_calls
        if "You are role-playing a user" in prompt:
            sim_calls += 1
            if sim_calls == 1:
                return {
                    "content": "Please reset my account password.",
                    "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
                }
            return {
                "content": "DONE",
                "usage": {"prompt_tokens": 25, "completion_tokens": 2, "total_tokens": 27},
            }
        return {
            "content": json.dumps(
                {"reasoning": "Goal satisfied.", "applicable": True, "score": 0.95}
            ),
            "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
        }

    def agent_responder(_turn_idx: int, _body: dict) -> dict:
        return {
            "output": "I have sent a password reset link to your email.",
            "model": "mock-agent",
            "usage": {"prompt_tokens": 14, "completion_tokens": 6, "total_tokens": 20},
        }

    with (
        _MockMultiTurnAgent(agent_responder) as agent_srv,
        FakeChatServer(judge_and_sim_reply) as judge_srv,
    ):
        ds = tmp_path / "goal.yaml"
        ds.write_text(
            dedent(
                f"""
                name: goal_conv
                target: {agent_srv.url}
                evaluators:
                  - name: turn_relevancy
                    mode: threshold
                    min_score: 0.7
                  - name: conversation_completeness
                    mode: threshold
                    min_score: 0.7
                tests:
                  - id: goal-01
                    persona: impatient customer
                    goal: Get a password reset link sent to my email
                    max_turns: 4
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
    assert sim_calls == 2
    assert len(agent_srv.requests) == 1
    assert agent_srv.requests[0]["body"]["messages"] == [
        {"role": "user", "content": "Please reset my account password."}
    ]

    db_path = tmp_path / ".eva" / "state.db"
    report = run_eva(tmp_path, "usage", "report", "--db", str(db_path))
    assert report.returncode == 0, report.stderr
    assert "Breakdown by Scope" in report.stdout
    assert _table_row(report.stdout, "agent")[:3] == ["14", "6", "20"]
    assert _table_row(report.stdout, "user_simulator")[:3] == ["45", "10", "55"]
    assert _table_row(report.stdout, "evaluator_judge")[:3] == ["60", "20", "80"]


def test_goal_driven_without_judge_model_exits_2_before_calling_target(tmp_path: Path):
    with _MockMultiTurnAgent(lambda _i, _b: {"output": "should not run"}) as agent_srv:
        ds = tmp_path / "goal_no_judge.yaml"
        ds.write_text(
            dedent(
                f"""
                name: goal_no_judge
                target: {agent_srv.url}
                evaluators:
                  - name: conversation_completeness
                    mode: threshold
                    min_score: 0.7
                tests:
                  - id: goal-01
                    goal: Ask for an invoice copy
                    max_turns: 3
                """
            ).lstrip()
        )
        proc = run_eva(tmp_path, "run", "--dataset", str(ds), "--format", "json")

    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert agent_srv.requests == []
    combined = proc.stdout + proc.stderr
    assert "EVA_JUDGE_MODEL" in combined or "judge" in combined.lower()


# ---------------------------------------------------------------------------
# Gateway POST /v1/contract/evaluate with messages + persona
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_contract_evaluate_messages_persona_and_skip(tmp_path: Path):
    from server.gateway import routes

    contract_file = tmp_path / "mt_contract.yaml"
    contract_file.write_text(
        yaml.dump(
            {
                "name": "mt_contract",
                "provider": "http://unreachable.invalid/respond",
                "evaluators": [
                    {
                        "name": "knowledge_retention",
                        "mode": "threshold",
                        "min_score": 0.7,
                    },
                    {
                        "name": "role_adherence",
                        "mode": "threshold",
                        "min_score": 0.7,
                        "persona": "default assistant",
                    },
                ],
            }
        )
    )
    registry = ContractRegistry()
    registry.load_file(contract_file)

    def judge_reply(_prompt: str) -> dict:
        return {
            "content": json.dumps(
                {"reasoning": "Retained context and stayed in persona.", "applicable": True, "score": 0.95}
            )
        }

    try:
        with FakeChatServer(judge_reply) as judge_srv:
            adapter = LiteLLMAdapter(
                "openai/mock-judge",
                base_url=f"{judge_srv.url}/v1",
                api_key="test-key",
            )
            app = create_app(registry=registry, judge_adapter=adapter)
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                with_msgs = await client.post(
                    "/v1/contract/evaluate",
                    json={
                        "contract": "mt_contract",
                        "output": "Ahoy Alice, yer name be Alice!",
                        "persona": "pirate captain",
                        "messages": [
                            {"role": "user", "content": "My name is Alice."},
                            {"role": "assistant", "content": "Ahoy Alice!"},
                            {"role": "user", "content": "What is my name?"},
                        ],
                    },
                )
                calls_after_first = len(judge_srv.requests)
                without_msgs = await client.post(
                    "/v1/contract/evaluate",
                    json={
                        "contract": "mt_contract",
                        "output": "Your name is Alice.",
                    },
                )
                calls_after_second = len(judge_srv.requests)
                prompts_sent = [r["body"]["messages"][-1]["content"] for r in judge_srv.requests]
    finally:
        routes.set_judge_adapter(None)
        routes.set_registry(None)
        routes.set_storage(None)

    assert with_msgs.status_code == 200, with_msgs.text
    body_ok = with_msgs.json()
    assert body_ok["eva_status"] == "pass"
    assert "skipped" not in body_ok
    assert calls_after_first == 2
    assert any("My name is Alice." in p for p in prompts_sent)
    assert any("pirate captain" in p for p in prompts_sent)

    assert without_msgs.status_code == 200, without_msgs.text
    body_skip = without_msgs.json()
    assert body_skip["eva_status"] == "pass"
    assert calls_after_second == calls_after_first
    assert body_skip["skipped"] == [
        {"evaluator": "knowledge_retention", "reason": "needs conversation history"},
        {"evaluator": "role_adherence", "reason": "needs conversation history"},
    ]
