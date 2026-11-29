from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from core import storage_schema
from core.chat_targets import ChatResult, ChatToolCall, TargetError
from core.dataset import ConversationDataset
from core.models import (
    Artifact,
    ConversationTestCase,
    EvaluatorResult,
    Invocation,
    Result,
    Score,
    ToolCall,
    Turn,
)
from core.plugins import EvaPlugin, EvaSpec, make_manager
from core.query import get_invocation_detail, list_invocations
from core.runner import Runner
from core.storage import SqliteStorage


def _make_judge_llm(
    responder,
    *,
    model: str = "openai/gpt-4o-mini",
    prompt_tokens: int = 20,
    completion_tokens: int = 10,
) -> AsyncMock:
    mock = AsyncMock()
    prompts: list[str] = []

    async def _complete(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        prompt_text = messages[0]["content"]
        prompts.append(prompt_text)
        reply = responder(prompt_text) if callable(responder) else responder
        completion = MagicMock()
        completion.content = reply
        completion.model = model
        completion.provider = "openai"
        completion.usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        return completion

    mock.complete = AsyncMock(side_effect=_complete)
    mock.prompts = prompts
    return mock


def _verdict(score: float, reasoning: str = "ok", applicable: bool = True) -> str:
    return json.dumps(
        {"reasoning": reasoning, "applicable": applicable, "score": score}
    )


def _table_columns(db_path: Path, table: str) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


# ---------------------------------------------------------------------------
# Pre-seeded turns & multi-turn history replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preseeded_system_and_assistant_turns_skip_target_and_per_turn_grading():
    seen_histories: list[list[dict[str, str]]] = []
    turn_replies = ["Live reply 0", "Live reply 1"]

    async def fake_agent(prompt: str, target: str, messages=None):
        seen_histories.append([dict(m) for m in messages])
        return turn_replies[len(seen_histories) - 1]

    llm = _make_judge_llm(_verdict(0.95, "relevant"))
    ds = ConversationDataset(
        name="seeded-conv",
        target="http://fake/agent",
        evaluators=[{"name": "turn_relevancy", "mode": "threshold", "min_score": 0.8}],
        tests=[
            ConversationTestCase(
                id="c-seeded",
                turns=[
                    Turn(role="system", content="You are a concise helper."),
                    Turn(role="assistant", content="Welcome! How can I help?"),
                    Turn(role="user", content="First question"),
                    Turn(role="assistant", content="Seeded intermediate note"),
                    Turn(role="user", content="Second question"),
                ],
            )
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=llm)
    run = await runner.execute_conversation(ds)

    assert run.passed is True
    assert len(seen_histories) == 2
    assert seen_histories[0] == [
        {"role": "system", "content": "You are a concise helper."},
        {"role": "assistant", "content": "Welcome! How can I help?"},
        {"role": "user", "content": "First question"},
    ]
    assert seen_histories[1] == [
        {"role": "system", "content": "You are a concise helper."},
        {"role": "assistant", "content": "Welcome! How can I help?"},
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "Live reply 0"},
        {"role": "assistant", "content": "Seeded intermediate note"},
        {"role": "user", "content": "Second question"},
    ]
    assert len(run.results) == 2
    assert [r.turn_index for r in run.results] == [0, 1]
    assert all(r.evaluator == "turn_relevancy" for r in run.results)
    assert llm.complete.await_count == 2


@pytest.mark.asyncio
async def test_multiturn_accumulates_messages_and_runner_execute_delegates():
    seen_histories: list[list[dict[str, str]]] = []
    seen_tools: list[Any] = []

    async def fake_agent(
        prompt: str, target: str, messages=None, tools=None, tool_choice=None
    ):
        seen_histories.append([dict(m) for m in messages])
        seen_tools.append((tools, tool_choice))
        return f"answer-{len(seen_histories)}"

    tool_def = [{"type": "function", "function": {"name": "lookup"}}]
    ds = ConversationDataset(
        name="accum-conv",
        target="http://fake/agent",
        evaluators=[{"name": "contains", "substring": "answer-3", "mode": "binary"}],
        tests=[
            ConversationTestCase(
                id="c-accum",
                tools=tool_def,
                tool_choice="auto",
                turns=[
                    Turn(role="user", content="u1"),
                    Turn(role="user", content="u2"),
                    Turn(role="user", content="u3"),
                ],
            )
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=fake_agent)
    run = await runner.execute(ds)

    assert run.passed is True
    assert len(seen_histories) == 3
    assert seen_histories[0] == [{"role": "user", "content": "u1"}]
    assert seen_histories[1] == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "answer-1"},
        {"role": "user", "content": "u2"},
    ]
    assert seen_histories[2] == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "answer-1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "answer-2"},
        {"role": "user", "content": "u3"},
    ]
    assert seen_tools == [(tool_def, "auto")] * 3
    assert len(run.results) == 1
    assert run.results[0].turn_index is None


@pytest.mark.asyncio
async def test_legacy_two_arg_call_agent_double_works_in_conversation_replay():
    prompts: list[str] = []

    async def two_arg_agent(prompt: str, target: str) -> str:
        prompts.append(prompt)
        return f"echo:{prompt}"

    ds = ConversationDataset(
        name="two-arg",
        target="http://fake/agent",
        evaluators=[{"name": "contains", "substring": "echo:second", "mode": "binary"}],
        tests=[
            ConversationTestCase(
                id="c1",
                turns=[
                    Turn(role="user", content="first"),
                    Turn(role="user", content="second"),
                ],
            )
        ],
    )
    runner = Runner(pm=make_manager(), call_agent=two_arg_agent)
    run = await runner.execute(ds)
    assert run.passed is True
    assert prompts == ["first", "second"]


# ---------------------------------------------------------------------------
# Per-turn vs conversation-level evaluators
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_turn_evaluators_called_once_per_live_turn_with_distinct_turn_index():
    async def fake_agent(prompt: str, target: str, messages=None):
        if "capital" in prompt:
            return ChatResult(
                text="The capital of France is Paris.",
                retrieval_context="France's capital is Paris; Eiffel Tower is 330m tall.",
            )
        return ChatResult(text="The Eiffel Tower is 330m tall.")

    llm = _make_judge_llm(_verdict(0.92, "accurate and relevant"))
    ds = ConversationDataset(
        name="per-turn-evals",
        target="http://fake/agent",
        evaluators=[
            {"name": "turn_relevancy", "mode": "threshold", "min_score": 0.7},
            {"name": "turn_faithfulness", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="pt-1",
                turns=[
                    Turn(role="user", content="What is the capital of France?"),
                    Turn(role="user", content="How tall is the Eiffel Tower?"),
                ],
            )
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=llm)
    run = await runner.execute(ds)

    assert run.passed is True
    assert len(run.results) == 4
    pairs = [(r.evaluator, r.turn_index) for r in run.results]
    assert pairs == [
        ("turn_relevancy", 0),
        ("turn_faithfulness", 0),
        ("turn_relevancy", 1),
        ("turn_faithfulness", 1),
    ]
    faith_prompts = [p for p in llm.prompts if "factual faithfulness" in p]
    assert len(faith_prompts) == 2
    assert "330m tall" in faith_prompts[0]
    assert "330m tall" in faith_prompts[1]


@pytest.mark.asyncio
async def test_conversation_level_evaluators_persona_override_tools_and_pluggy():
    turn_idx = {"n": 0}

    async def fake_agent(prompt: str, target: str, messages=None):
        i = turn_idx["n"]
        turn_idx["n"] += 1
        if i == 0:
            return ChatResult(
                text="Ahoy Alice! Checking your order now.",
                tool_calls=[ChatToolCall(name="lookup_order", args={"id": "42"})],
            )
        return ChatResult(
            text="Ahoy Alice, yer order 42 from Paris be refunded!",
            tool_calls=[ChatToolCall(name="issue_refund", args={"id": "42"})],
        )

    plugin_seen: list[dict[str, Any]] = []

    class HistoryCheckingPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            plugin_seen.append(context)
            return Score(
                value=1.0 if len(context["conversation_history"]) >= 2 else 0.0,
                metadata={"evaluator_id": "custom_conv_check"},
            )

    llm = _make_judge_llm(_verdict(0.9, "great"))
    pm = make_manager()
    pm.register(HistoryCheckingPlugin())

    ds = ConversationDataset(
        name="conv-level",
        target="http://fake/agent",
        evaluators=[
            {"name": "knowledge_retention", "mode": "threshold", "min_score": 0.7},
            {"name": "conversation_completeness", "mode": "threshold", "min_score": 0.7},
            {
                "name": "role_adherence",
                "persona": "default-bot",
                "mode": "threshold",
                "min_score": 0.7,
            },
            {"name": "tool_correctness", "mode": "threshold", "min_score": 0.7},
            {"name": "custom_conv_check", "mode": "binary"},
        ],
        tests=[
            ConversationTestCase(
                id="c-pirate",
                persona="pirate",
                expected_tools=["lookup_order", "issue_refund"],
                expected_args={"issue_refund": {"id": "42"}},
                turns=[
                    Turn(role="user", content="Hi, I am Alice from Paris. Check order 42."),
                    Turn(role="user", content="Please refund it."),
                ],
            ),
            ConversationTestCase(
                id="c-fallback",
                expected_tools=["lookup_order"],
                turns=[Turn(role="user", content="Check order 99.")],
            ),
        ],
    )

    runner = Runner(pm=pm, call_agent=fake_agent, llm_adapter=llm, concurrency="sequential")
    run = await runner.execute(ds)

    assert run.passed is True
    c1_results = [r for r in run.results if r.test_id == "c-pirate"]
    assert {r.evaluator for r in c1_results} == {
        "knowledge_retention",
        "conversation_completeness",
        "role_adherence",
        "tool_correctness",
        "custom_conv_check",
    }
    assert all(r.turn_index is None for r in c1_results)

    # Role adherence used case persona 'pirate' on c-pirate and fell back to 'default-bot' on c-fallback
    role_prompts = [p for p in llm.prompts if "persona" in p]
    assert len(role_prompts) == 2
    assert "'pirate'" in role_prompts[0]
    assert "'default-bot'" in role_prompts[1]

    # Tool correctness saw aggregated tool calls across both turns of c-pirate
    tool_prompts = [p for p in llm.prompts if "Expected tools:" in p]
    assert "lookup_order" in tool_prompts[0]
    assert "issue_refund" in tool_prompts[0]

    # Pluggy hook saw full 4-message transcript and 2 aggregated tool events for c-pirate
    assert len(plugin_seen) == 2
    assert len(plugin_seen[0]["conversation_history"]) == 4
    assert [e.tool_name for e in plugin_seen[0]["tool_events"]] == [
        "lookup_order",
        "issue_refund",
    ]


@pytest.mark.asyncio
async def test_na_judge_verdict_excluded_from_denominators():
    async def fake_agent(prompt: str, target: str, messages=None):
        return "Hello!"

    def _respond(prompt_text: str) -> str:
        if "relevant" in prompt_text:
            return _verdict(1.0, "not applicable", applicable=False)
        return _verdict(0.9, "good retention", applicable=True)

    llm = _make_judge_llm(_respond)
    ds = ConversationDataset(
        name="na-conv",
        target="http://fake/agent",
        evaluators=[
            {"name": "turn_relevancy", "mode": "threshold", "min_score": 0.8},
            {"name": "knowledge_retention", "mode": "threshold", "min_score": 0.8},
        ],
        tests=[ConversationTestCase(id="c-na", turns=[Turn(role="user", content="Hi")])],
    )
    runner = Runner(pm=make_manager(), call_agent=fake_agent, llm_adapter=llm)
    run = await runner.execute(ds)
    assert run.passed is True
    assert len(run.cases) == 1
    assert run.cases[0].scored is True
    assert run.cases[0].passed is True


# ---------------------------------------------------------------------------
# SqliteStorage persistence & 1.2.0 -> 1.3.0 migration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_storage_persists_transcript_turn_indexes_usage_and_case_result(
    tmp_path: Path,
):
    db_path = tmp_path / "conv.db"
    storage = SqliteStorage(f"sqlite:///{db_path}")

    turn_num = {"n": 0}

    async def fake_agent(prompt: str, target: str, messages=None):
        i = turn_num["n"]
        turn_num["n"] += 1
        return ChatResult(
            text=f"reply-{i}",
            provider="openai",
            model="gpt-4o-mini",
            usage={"prompt_tokens": 10 + i, "completion_tokens": 5 + i, "total_tokens": 15 + 2 * i},
            latency_ms=40 + i,
            finish_reason="stop",
            tool_calls=[ChatToolCall(name=f"tool_{i}", args={"step": i})],
        )

    llm = _make_judge_llm(_verdict(0.95, "solid"))
    ds = ConversationDataset(
        name="persist-conv",
        target="http://fake/agent",
        evaluators=[
            {"name": "turn_relevancy", "mode": "threshold", "min_score": 0.7},
            {"name": "knowledge_retention", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="c-store",
                turns=[
                    Turn(role="system", content="Be helpful."),
                    Turn(role="user", content="Turn zero"),
                    Turn(role="user", content="Turn one"),
                ],
            )
        ],
    )

    runner = Runner(
        pm=make_manager(),
        call_agent=fake_agent,
        llm_adapter=llm,
        storage=storage,
    )
    run = await runner.execute(ds)
    storage.save_run(run)

    invs = list_invocations(storage, run_id=run.run_id)
    assert len(invs) == 1
    inv = invs[0]
    assert inv.transcript_artifact_id is not None

    detail = get_invocation_detail(storage, inv.invocation_id)
    assert detail["invocation"].transcript_artifact_id == inv.transcript_artifact_id

    transcript_arts = [a for a in detail["artifacts"] if a.kind == "transcript"]
    assert len(transcript_arts) == 1
    assert transcript_arts[0].artifact_id == inv.transcript_artifact_id
    assert transcript_arts[0].content_type == "application/json"
    transcript = json.loads(transcript_arts[0].json_content)
    assert transcript == [
        {"role": "system", "content": "Be helpful."},
        {"role": "user", "content": "Turn zero"},
        {"role": "assistant", "content": "reply-0"},
        {"role": "user", "content": "Turn one"},
        {"role": "assistant", "content": "reply-1"},
    ]

    er_by_key = {(er.evaluator, er.turn_index) for er in detail["evaluator_results"]}
    assert er_by_key == {
        ("turn_relevancy", 0),
        ("turn_relevancy", 1),
        ("knowledge_retention", None),
    }

    tcs = detail["tool_calls"]
    assert [(tc.tool_name, tc.turn_index) for tc in tcs] == [
        ("tool_0", 0),
        ("tool_1", 1),
    ]

    agent_usage = [u for u in detail["usage_records"] if u.scope == "agent"]
    judge_usage = [u for u in detail["usage_records"] if u.scope == "evaluator_judge"]
    assert len(agent_usage) == 2
    assert len(judge_usage) == 3  # 2 per-turn + 1 conversation-level

    case_rows = storage.get_case_results("persist-conv", ds.result_target_id)
    assert len(case_rows) == 1
    assert case_rows[0].case == "c-store"
    assert case_rows[0].passed is True

    # Re-open persisted Run and verify turn_index round-trips on Result
    loaded_run = storage.get_run(run.run_id)
    assert loaded_run is not None
    assert [(r.evaluator, r.turn_index) for r in loaded_run.results] == [
        ("turn_relevancy", 0),
        ("turn_relevancy", 1),
        ("knowledge_retention", None),
    ]


V1_2_0_DDL = """
CREATE TABLE runrecord (
    run_id VARCHAR NOT NULL,
    dataset VARCHAR NOT NULL,
    target VARCHAR NOT NULL,
    started_at DATETIME NOT NULL,
    duration_ms INTEGER NOT NULL,
    passed BOOLEAN NOT NULL,
    results_json VARCHAR NOT NULL,
    skipped_json VARCHAR,
    repeat INTEGER DEFAULT 1,
    k INTEGER DEFAULT 1,
    pass_at_1 REAL,
    pass_at_k REAL,
    pass_pow_k REAL,
    PRIMARY KEY (run_id)
);
CREATE TABLE artifactrecord (
    artifact_id VARCHAR NOT NULL,
    kind VARCHAR NOT NULL,
    content_type VARCHAR NOT NULL,
    storage_backend VARCHAR NOT NULL,
    text_content VARCHAR,
    json_content VARCHAR,
    blob_path VARCHAR,
    sha256 VARCHAR,
    size_bytes INTEGER,
    redacted BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (artifact_id)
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
    attempt_index INTEGER DEFAULT 0,
    PRIMARY KEY (invocation_id)
);
CREATE TABLE evaluatorresultrecord (
    evaluator_result_id VARCHAR NOT NULL,
    invocation_id VARCHAR NOT NULL,
    evaluator VARCHAR NOT NULL,
    mode VARCHAR,
    min_score REAL,
    score_value REAL,
    passed BOOLEAN,
    reason VARCHAR,
    duration_ms INTEGER,
    metadata_json VARCHAR,
    PRIMARY KEY (evaluator_result_id)
);
CREATE TABLE toolcallrecord (
    tool_call_id VARCHAR NOT NULL,
    invocation_id VARCHAR NOT NULL,
    step_index INTEGER NOT NULL,
    tool_name VARCHAR NOT NULL,
    args_artifact_id VARCHAR,
    result_artifact_id VARCHAR,
    error_text VARCHAR,
    started_at DATETIME NOT NULL,
    duration_ms INTEGER,
    status VARCHAR NOT NULL,
    trace_id VARCHAR,
    span_id VARCHAR,
    metadata_json VARCHAR,
    PRIMARY KEY (tool_call_id)
);
"""


def test_storage_schema_migration_1_2_0_to_1_3_0(tmp_path: Path):
    db_path = tmp_path / ".eva" / "state.db"
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(V1_2_0_DDL)
        conn.execute(
            "INSERT INTO runrecord VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "r-120",
                "ds",
                "http://t",
                "2026-01-01 00:00:00.000000",
                10,
                1,
                json.dumps([]),
                json.dumps([]),
                1,
                1,
                None,
                None,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO invocationrecord VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "inv-120",
                "r-120",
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
                0,
            ),
        )
        conn.execute(
            "INSERT INTO evaluatorresultrecord VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("er-120", "inv-120", "contains", "binary", 1.0, 1.0, 1, "ok", 5, None),
        )
        conn.execute(
            "INSERT INTO toolcallrecord VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "tc-120",
                "inv-120",
                0,
                "search",
                None,
                None,
                None,
                "2026-01-01 00:00:00.000000",
                3,
                "success",
                None,
                None,
                None,
            ),
        )

    assert "transcript_artifact_id" not in _table_columns(db_path, "invocationrecord")
    assert "turn_index" not in _table_columns(db_path, "evaluatorresultrecord")
    assert "turn_index" not in _table_columns(db_path, "toolcallrecord")

    storage = SqliteStorage(f"sqlite:///{db_path}")

    assert storage_schema.SCHEMA_VERSION == "1.3.0"
    assert "transcript_artifact_id" in _table_columns(db_path, "invocationrecord")
    assert "turn_index" in _table_columns(db_path, "evaluatorresultrecord")
    assert "turn_index" in _table_columns(db_path, "toolcallrecord")

    version_file = (
        storage_schema.schema_dir(db_path) / storage_schema.SCHEMA / "version"
    )
    assert version_file.read_text() == "1.3.0"

    # Legacy 1.2.0 rows read cleanly with None defaults
    detail = get_invocation_detail(storage, "inv-120")
    assert detail["invocation"].transcript_artifact_id is None
    assert detail["evaluator_results"][0].turn_index is None
    assert detail["tool_calls"][0].turn_index is None

    # New 1.3.0 rows persist transcript_artifact_id and turn_index cleanly
    now = datetime.now(tz=timezone.utc)
    t_art = Artifact(
        artifact_id=str(uuid.uuid4()),
        kind="transcript",
        content_type="application/json",
        storage_backend="inline",
        json_content=json.dumps([{"role": "user", "content": "hi"}]),
        created_at=now,
    )
    new_inv = Invocation(
        invocation_id="inv-130",
        run_id="r-120",
        source="offline_run",
        target="http://t",
        started_at=now,
        status="pass",
        transcript_artifact_id=t_art.artifact_id,
    )
    new_er = EvaluatorResult(
        evaluator_result_id="er-130",
        invocation_id="inv-130",
        evaluator="turn_relevancy",
        score_value=0.9,
        passed=True,
        turn_index=2,
    )
    storage.save_invocation(new_inv, [new_er], [t_art])
    got = get_invocation_detail(storage, "inv-130")
    assert got["invocation"].transcript_artifact_id == t_art.artifact_id
    assert got["evaluator_results"][0].turn_index == 2
    assert any(a.kind == "transcript" for a in got["artifacts"])
    assert ToolCall(
        tool_call_id="x",
        invocation_id="inv-130",
        step_index=0,
        tool_name="t",
        started_at=now,
        status="success",
        turn_index=1,
    ).turn_index == 1
    assert Result(
        test_id="c1",
        evaluator="turn_relevancy",
        score=Score(value=1.0),
        mode="binary",
        duration_ms=1,
        turn_index=0,
    ).turn_index == 0


# ---------------------------------------------------------------------------
# Repeat / pass@k / pass^k on ConversationDataset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_conversation_repeat_2_computes_pass_at_k_metrics():
    calls = {"n": 0}

    async def flaky_agent(prompt: str, target: str, messages=None):
        idx = calls["n"]
        calls["n"] += 1
        # Attempt 0 (calls 0, 1) passes; attempt 1 (calls 2, 3) fails
        return "good-answer" if idx < 2 else "bad-answer"

    ds = ConversationDataset(
        name="rep-conv",
        target="http://fake/agent",
        evaluators=[{"name": "contains", "substring": "good-answer", "mode": "binary"}],
        tests=[
            ConversationTestCase(
                id="c-rep",
                turns=[
                    Turn(role="user", content="u1"),
                    Turn(role="user", content="u2"),
                ],
            )
        ],
    )

    runner = Runner(pm=make_manager(), call_agent=flaky_agent, concurrency="sequential")
    run = await runner.execute(ds, repeat=2)

    assert run.repeat == 2
    assert run.k == 2
    assert run.pass_at_1 == pytest.approx(0.5)
    assert run.pass_at_k == pytest.approx(1.0)
    assert run.pass_pow_k == pytest.approx(0.0)
    assert [r.attempt_index for r in run.results] == [0, 1]
    assert [r.passed for r in run.results] == [True, False]
    assert run.passed is False

    with pytest.raises(ValueError, match="cannot exceed repeat"):
        await runner.execute_conversation(ds, repeat=2, k=3)


# ---------------------------------------------------------------------------
# TargetError mid-conversation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_target_error_mid_conversation_stops_replay_and_preserves_other_cases(
    tmp_path: Path,
):
    storage = SqliteStorage(f"sqlite:///{tmp_path}/err.db")
    seen_prompts: list[str] = []

    async def failing_agent(prompt: str, target: str, messages=None):
        seen_prompts.append(prompt)
        if prompt == "boom-turn":
            raise TargetError("HTTP 503: upstream unavailable")
        return f"ok:{prompt}"

    llm = _make_judge_llm(_verdict(0.95, "good"))
    ds = ConversationDataset(
        name="err-conv",
        target="http://fake/agent",
        evaluators=[
            {"name": "turn_relevancy", "mode": "threshold", "min_score": 0.7},
            {"name": "knowledge_retention", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="c-fail",
                turns=[
                    Turn(role="user", content="first-ok"),
                    Turn(role="user", content="boom-turn"),
                    Turn(role="user", content="never-called"),
                ],
            ),
            ConversationTestCase(
                id="c-ok",
                turns=[
                    Turn(role="user", content="healthy-1"),
                    Turn(role="user", content="healthy-2"),
                ],
            ),
        ],
    )

    runner = Runner(
        pm=make_manager(),
        call_agent=failing_agent,
        llm_adapter=llm,
        storage=storage,
        concurrency="sequential",
    )
    run = await runner.execute(ds)

    assert "never-called" not in seen_prompts
    assert seen_prompts == ["first-ok", "boom-turn", "healthy-1", "healthy-2"]
    assert run.passed is False

    fail_results = [r for r in run.results if r.test_id == "c-fail"]
    assert any(r.evaluator == "target" and not r.passed for r in fail_results)
    # Conversation-level judge must NOT run on failed attempt
    assert not any(r.evaluator == "knowledge_retention" for r in fail_results)

    ok_results = [r for r in run.results if r.test_id == "c-ok"]
    assert len(ok_results) == 3  # 2 per-turn + 1 conversation-level
    assert all(r.passed for r in ok_results)

    # Storage: failed case has status=upstream_error and is excluded from CaseResultStore
    invs = {inv.test_id: inv for inv in list_invocations(storage, run_id=run.run_id)}
    assert invs["c-fail"].status == "upstream_error"
    assert invs["c-ok"].status == "pass"

    stored_cases = storage.get_case_results("err-conv", ds.result_target_id)
    assert [c.case for c in stored_cases] == ["c-ok"]


# ---------------------------------------------------------------------------
# CLI dispatch for ConversationDataset
# ---------------------------------------------------------------------------


def test_cli_run_conversation_dataset_plain_json_repeat_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cli.main import app

    monkeypatch.chdir(tmp_path)
    ds_file = tmp_path / "conv.yaml"
    ds_file.write_text(
        yaml.safe_dump(
            {
                "name": "cli-conv",
                "target": "http://fake/agent",
                "conversation": True,
                "evaluators": [
                    {"name": "contains", "substring": "turn-2", "mode": "binary"}
                ],
                "tests": [
                    {
                        "id": "c1",
                        "turns": [
                            {"role": "system", "content": "sys"},
                            {"role": "user", "content": "turn-1"},
                            {"role": "user", "content": "turn-2"},
                        ],
                    }
                ],
            }
        )
    )

    posted: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, text: str) -> None:
            self.text = text
            self.headers = {"content-type": "application/json"}

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict):
            posted.append(json)
            return _FakeResp(
                __import__("json").dumps({"output": f"reply:{json['input']}"})
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    # Plain (--no-tui)
    res_plain = CliRunner().invoke(app, ["run", "--dataset", str(ds_file), "--no-tui"])
    assert res_plain.exit_code == 0, res_plain.output
    assert len(posted) == 2
    assert posted[0]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "turn-1"},
    ]
    assert posted[1]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "turn-1"},
        {"role": "assistant", "content": "reply:turn-1"},
        {"role": "user", "content": "turn-2"},
    ]

    # --missing skips c1 now that its result is stored
    posted.clear()
    res_missing = CliRunner().invoke(
        app, ["run", "--dataset", str(ds_file), "--missing", "--no-tui"]
    )
    assert res_missing.exit_code == 0, res_missing.output
    assert posted == []
    assert "Nothing to run" in res_missing.output

    # TUI mode (default without --no-tui)
    res_tui = CliRunner().invoke(app, ["run", "--dataset", str(ds_file)])
    assert res_tui.exit_code == 0, res_tui.output
    assert "PASSED" in res_tui.output

    # --format json with --repeat 2
    res_json = CliRunner().invoke(
        app,
        ["run", "--dataset", str(ds_file), "--repeat", "2", "--format", "json"],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert payload["repeat"] == 2
    assert payload["k"] == 2
    assert payload["pass_at_1"] == pytest.approx(1.0)
    assert payload["pass_at_k"] == pytest.approx(1.0)
    assert payload["pass_pow_k"] == pytest.approx(1.0)
    assert len(payload["results"]) == 2


@pytest.mark.asyncio
async def test_conversation_runner_executes_async_and_sync_run_eval_plugins():
    import asyncio as _asyncio
    from unittest.mock import AsyncMock, MagicMock
    from core.evaluators.llm_judge import CriteriaJudgeEvaluator

    caller_loop = _asyncio.get_running_loop()
    seen_loops: list[object] = []

    reply = json.dumps(
        {
            "verdicts": [
                {"id": "conv_rule", "reasoning": "Consistent.", "applicable": True, "score": 0.9}
            ]
        }
    )
    fake_llm = AsyncMock()
    comp = MagicMock()
    comp.content = reply
    fake_llm.complete = AsyncMock(return_value=comp)

    class SyncConvPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            return Score(
                value=1.0 if len(context["conversation_history"]) == 4 else 0.0,
                metadata={"evaluator_id": "sync_conv"},
            )

    class AsyncConvCriteriaPlugin(EvaPlugin):
        def __init__(self, llm):
            self._judge = CriteriaJudgeEvaluator(llm_adapter=llm, name="async_conv_criteria")

        @EvaSpec.hook_impl
        async def run_eval(self, response: str, context: dict) -> Score:
            seen_loops.append(_asyncio.get_running_loop())
            return await self._judge.evaluate(
                prompt="final turn",
                response=response,
                conversation_history=context["conversation_history"],
                metadata=context.get("metadata"),
            )

    async def fake_agent(prompt: str, target: str, messages=None) -> str:
        return f"reply:{prompt}"

    pm = make_manager()
    pm.register(SyncConvPlugin())
    pm.register(AsyncConvCriteriaPlugin(fake_llm))

    ds = ConversationDataset(
        name="conv-async-plugins",
        target="http://fake/agent",
        evaluators=[
            {"name": "sync_conv", "mode": "binary"},
            {"name": "async_conv_criteria", "mode": "threshold", "min_score": 0.7},
        ],
        tests=[
            ConversationTestCase(
                id="c1",
                turns=[
                    Turn(role="user", content="Hi"),
                    Turn(role="user", content="Bye"),
                ],
                metadata={
                    "criteria": [{"id": "conv_rule", "criterion": "Replies politely across turns"}]
                },
            )
        ],
    )

    run = await Runner(pm=pm, call_agent=fake_agent, concurrency="sequential").execute(ds)

    assert run.passed is True
    assert seen_loops == [caller_loop]
    assert fake_llm.complete.await_count == 1
    by_name = {r.evaluator: r for r in run.results}
    assert set(by_name.keys()) == {"sync_conv", "async_conv_criteria"}
    assert by_name["sync_conv"].score.value == pytest.approx(1.0)
    assert by_name["async_conv_criteria"].score.value == pytest.approx(1.0)
    assert [c["id"] for c in by_name["async_conv_criteria"].score.metadata["criteria"]] == [
        "conv_rule"
    ]
