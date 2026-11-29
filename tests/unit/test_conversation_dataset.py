# tests/unit/test_conversation_dataset.py
import hashlib
import json
from pathlib import Path
import tempfile

import pytest
import yaml
from pydantic import ValidationError

from core import append_only as ao
from core.dataset import (
    CONVERSATION_HASH_FIELDS,
    ConversationDataset,
    Dataset,
    EvaTestCase,
    case_hash,
    load_conversation_dataset,
    load_dataset,
)
from core.models import ConversationTestCase, Turn


SAMPLE_YAML = """\
name: my-conv-dataset
target: http://localhost:8000/chat
conversation: true
tests:
  - id: tc-001
    turns:
      - role: user
        content: What is your name?
      - role: assistant
        content: My name is Eva.
      - role: user
        content: How old are you?
    expected_output: I am a new assistant.
"""

META = {
    "source": "hand",
    "licence": "CC0-1.0",
    "added": "2026-01-02",
    "origin": "handwritten",
}

CHAT = {
    "provider": "openai",
    "base_url": "http://h/v1",
    "model": "m",
    "temperature": 0.0,
}

SAMPLE_TOOLS = [{"type": "function", "function": {"name": "lookup"}}]


# ---------------------------------------------------------------------------
# Turn model
# ---------------------------------------------------------------------------


def test_turn_valid_user():
    t = Turn(role="user", content="Hello")
    assert t.role == "user"
    assert t.content == "Hello"


def test_turn_valid_assistant():
    t = Turn(role="assistant", content="Hi there")
    assert t.role == "assistant"


def test_turn_valid_system():
    t = Turn(role="system", content="You are a helpful assistant.")
    assert t.role == "system"
    assert t.content == "You are a helpful assistant."


def test_turn_invalid_role():
    with pytest.raises(ValidationError):
        Turn(role="tool", content="result")


# ---------------------------------------------------------------------------
# ConversationTestCase
# ---------------------------------------------------------------------------


def test_conversation_test_case_parses_turns():
    raw = {
        "id": "tc-001",
        "turns": [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi"},
        ],
        "expected_output": "Hi",
    }
    tc = ConversationTestCase.model_validate(raw)
    assert tc.id == "tc-001"
    assert len(tc.turns) == 3
    assert tc.turns[0].role == "system"
    assert tc.turns[1].role == "user"
    assert tc.turns[2].role == "assistant"
    assert tc.expected_output == "Hi"


def test_conversation_test_case_defaults():
    tc = ConversationTestCase(id="x")
    assert tc.turns == []
    assert tc.expected_output is None
    assert tc.retrieval_context is None
    assert tc.tools is None
    assert tc.tool_choice is None
    assert tc.expected_tools is None
    assert tc.expected_args is None
    assert tc.persona is None
    assert tc.goal is None
    assert tc.max_turns == 8
    assert tc.supersedes is None
    assert tc.metadata == {}


def test_conversation_test_case_full_fields():
    tc = ConversationTestCase(
        id="tc-full",
        goal="Resolve a refund request",
        persona="Impatient customer",
        max_turns=5,
        retrieval_context="Refund window is 30 days.",
        tools=SAMPLE_TOOLS,
        tool_choice="required",
        expected_tools=["lookup"],
        expected_args={"lookup": {"order_id": "123"}},
        supersedes="tc-old",
        metadata={"tag": "billing"},
    )
    assert tc.turns == []
    assert tc.goal == "Resolve a refund request"
    assert tc.persona == "Impatient customer"
    assert tc.max_turns == 5
    assert tc.retrieval_context == "Refund window is 30 days."
    assert tc.tools == SAMPLE_TOOLS
    assert tc.tool_choice == "required"
    assert tc.expected_tools == ["lookup"]
    assert tc.expected_args == {"lookup": {"order_id": "123"}}
    assert tc.supersedes == "tc-old"
    assert tc.metadata == {"tag": "billing"}


@pytest.mark.parametrize("bad_max_turns", [0, -1, -10])
def test_conversation_test_case_max_turns_ge_1(bad_max_turns):
    with pytest.raises(ValidationError):
        ConversationTestCase(id="x", goal="g", max_turns=bad_max_turns)


def test_conversation_test_case_max_turns_1_valid():
    tc = ConversationTestCase(id="x", goal="g", max_turns=1)
    assert tc.max_turns == 1


def test_conversation_test_case_tool_choice_requires_tools():
    with pytest.raises(ValidationError, match="tool_choice requires tools"):
        ConversationTestCase(id="x", tool_choice="auto")
    with pytest.raises(ValidationError, match="tool_choice requires tools"):
        ConversationTestCase(id="x", tools=[], tool_choice="required")


# ---------------------------------------------------------------------------
# ConversationDataset parity with Dataset
# ---------------------------------------------------------------------------


def test_conversation_dataset_chat_target_and_result_target_id():
    ds = ConversationDataset(name="c", target=CHAT)
    assert ds.chat is not None
    assert ds.chat.provider == "openai"
    assert ds.chat.model == "m"
    assert ds.target == "openai:m@http://h/v1"
    assert ds.result_target_id == "openai:m"

    ds_chat_id = ConversationDataset(name="c", target={**CHAT, "id": "pinned-chat"})
    assert ds_chat_id.result_target_id == "pinned-chat"

    ds_explicit = ConversationDataset(name="c", target=CHAT, target_id="explicit-id")
    assert ds_explicit.result_target_id == "explicit-id"

    ds_url = ConversationDataset(name="c", target="http://localhost:8000/chat")
    assert ds_url.chat is None
    assert ds_url.result_target_id == "http://localhost:8000/chat"


def test_conversation_dataset_unknown_chat_provider_rejected():
    with pytest.raises(ValidationError, match="unknown chat provider"):
        ConversationDataset(name="c", target={"provider": "bogus", "model": "m"})


def test_conversation_dataset_reserved_evaluator_name():
    with pytest.raises(ValidationError, match="reserved"):
        ConversationDataset(
            name="c",
            target="http://localhost:8000/chat",
            evaluators=[{"name": "target"}],
        )


def test_conversation_dataset_append_only_scored_tests():
    t1 = ConversationTestCase(id="a", turns=[Turn(role="user", content="hi")])
    t2 = ConversationTestCase(
        id="a2", turns=[Turn(role="user", content="hello")], supersedes="a"
    )
    t3 = ConversationTestCase(id="b", goal="ask balance")

    ds_normal = ConversationDataset(
        name="c", target="http://x/chat", append_only=False, tests=[t1, t2, t3]
    )
    assert [t.id for t in ds_normal.scored_tests()] == ["a", "a2", "b"]

    ds_ao = ConversationDataset(
        name="c", target="http://x/chat", append_only=True, tests=[t1, t2, t3]
    )
    assert [t.id for t in ds_ao.scored_tests()] == ["a2", "b"]


# ---------------------------------------------------------------------------
# case_hash stability and ConversationTestCase hashing
# ---------------------------------------------------------------------------


def test_case_hash_eva_test_case_unchanged():
    expected = hashlib.sha256(b'{"id":"c1","input":"hello"}').hexdigest()
    assert case_hash(EvaTestCase(id="c1", input="hello")) == expected
    assert case_hash({"id": "c1", "input": "hello"}) == expected


def test_case_hash_scripted_conversation_omits_max_turns():
    turns = [Turn(role="user", content="hi")]
    tc_default = ConversationTestCase(id="c1", turns=turns)
    tc_custom_max = ConversationTestCase(id="c1", turns=turns, max_turns=25)
    expected = hashlib.sha256(
        b'{"id":"c1","turns":[{"content":"hi","role":"user"}]}'
    ).hexdigest()

    assert case_hash(tc_default) == expected
    assert case_hash(tc_custom_max) == expected
    assert case_hash({"id": "c1", "turns": [{"role": "user", "content": "hi"}]}) == expected


def test_case_hash_goal_conversation_includes_max_turns():
    tc_8 = ConversationTestCase(id="g1", goal="book flight", max_turns=8)
    tc_12 = ConversationTestCase(id="g1", goal="book flight", max_turns=12)
    expected_8 = hashlib.sha256(
        b'{"goal":"book flight","id":"g1","max_turns":8,"turns":[]}'
    ).hexdigest()

    assert case_hash(tc_8) == expected_8
    assert case_hash({"id": "g1", "goal": "book flight"}) == expected_8
    assert case_hash(tc_12) != case_hash(tc_8)


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", "other"),
        ("turns", [{"role": "user", "content": "different"}]),
        ("expected_output", "expected"),
        ("retrieval_context", "ctx"),
        ("tools", SAMPLE_TOOLS),
        ("expected_tools", ["lookup"]),
        ("expected_args", {"lookup": {"k": "v"}}),
        ("persona", "skeptical user"),
        ("goal", "get refund"),
        ("supersedes", "prev"),
    ],
)
def test_case_hash_covers_conversation_fields(field, value):
    base = {"id": "c1", "turns": [{"role": "user", "content": "hi"}]}
    mutated = {**base, field: value}
    assert case_hash(mutated) != case_hash(base)


def test_case_hash_covers_conversation_tool_choice_and_ignores_metadata():
    base = {"id": "c1", "turns": [{"role": "user", "content": "hi"}], "tools": SAMPLE_TOOLS}
    assert case_hash({**base, "tool_choice": "required"}) != case_hash(base)
    assert case_hash({**base, "metadata": {"origin": "handwritten"}}) == case_hash(base)
    assert set(CONVERSATION_HASH_FIELDS) >= {
        "id",
        "turns",
        "expected_output",
        "retrieval_context",
        "tools",
        "tool_choice",
        "expected_tools",
        "expected_args",
        "persona",
        "goal",
        "max_turns",
        "supersedes",
    }


# ---------------------------------------------------------------------------
# load_conversation_dataset
# ---------------------------------------------------------------------------


def test_load_conversation_dataset_from_yaml():
    with tempfile.NamedTemporaryFile(suffix=".yaml", mode="w", delete=False) as f:
        f.write(SAMPLE_YAML)
        tmp = Path(f.name)

    try:
        ds = load_conversation_dataset(tmp)
        assert ds.name == "my-conv-dataset"
        assert ds.target == "http://localhost:8000/chat"
        assert len(ds.tests) == 1
        tc = ds.tests[0]
        assert tc.id == "tc-001"
        assert len(tc.turns) == 3
        assert tc.turns[0].role == "user"
        assert tc.turns[1].role == "assistant"
        assert tc.expected_output == "I am a new assistant."
    finally:
        tmp.unlink()


def test_load_conversation_dataset_target_override():
    with tempfile.NamedTemporaryFile(suffix=".yaml", mode="w", delete=False) as f:
        f.write(SAMPLE_YAML)
        tmp = Path(f.name)

    try:
        ds = load_conversation_dataset(tmp, target="http://override/api")
        assert ds.target == "http://override/api"
    finally:
        tmp.unlink()


def test_load_conversation_dataset_chat_and_target_id(tmp_path: Path):
    p = tmp_path / "conv.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "name": "conv",
                "target": CHAT,
                "conversation": True,
                "tests": [{"id": "c1", "goal": "say hello"}],
            }
        )
    )
    ds = load_conversation_dataset(
        p, chat={"model": "override-model", "base_url": None}, target_id="my-target"
    )
    assert isinstance(ds, ConversationDataset)
    assert ds.chat is not None
    assert ds.chat.model == "override-model"
    assert ds.chat.base_url == "http://h/v1"
    assert ds.result_target_id == "my-target"

    with pytest.raises(ValueError, match="mutually exclusive"):
        load_conversation_dataset(p, target="http://x", chat={"model": "m"})


def test_load_conversation_dataset_not_found():
    with pytest.raises(FileNotFoundError):
        load_conversation_dataset(Path("/nonexistent/path.yaml"))


# ---------------------------------------------------------------------------
# load_dataset auto-detection
# ---------------------------------------------------------------------------


def test_load_dataset_auto_detects_yaml_conversation_flag(tmp_path: Path):
    p = tmp_path / "flagged.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "name": "flagged",
                "target": CHAT,
                "conversation": True,
                "tests": [
                    {
                        "id": "c1",
                        "turns": [{"role": "user", "content": "hi"}],
                    }
                ],
            }
        )
    )
    ds = load_dataset(p, chat={"model": "m2"}, target_id="tid")
    assert isinstance(ds, ConversationDataset)
    assert ds.chat is not None and ds.chat.model == "m2"
    assert ds.result_target_id == "tid"
    assert isinstance(ds.tests[0], ConversationTestCase)


def test_load_dataset_auto_detects_yaml_turns_without_flag(tmp_path: Path):
    p = tmp_path / "turns.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "name": "turns-only",
                "target": "http://localhost:8000/chat",
                "tests": [
                    {
                        "id": "c1",
                        "turns": [
                            {"role": "user", "content": "Hello"},
                            {"role": "assistant", "content": "Hi"},
                        ],
                    }
                ],
            }
        )
    )
    ds = load_dataset(p)
    assert isinstance(ds, ConversationDataset)
    assert len(ds.tests) == 1
    assert ds.tests[0].turns[0].content == "Hello"


def test_load_dataset_auto_detects_yaml_and_jsonl_goal(tmp_path: Path):
    py = tmp_path / "goal.yaml"
    py.write_text(
        yaml.safe_dump(
            {
                "name": "goal-suite",
                "target": "http://localhost:8000/chat",
                "tests": [
                    {
                        "id": "g1",
                        "goal": "Get a refund",
                        "persona": "Polite buyer",
                        "max_turns": 6,
                    }
                ],
            }
        )
    )
    ds_y = load_dataset(py)
    assert isinstance(ds_y, ConversationDataset)
    assert ds_y.tests[0].goal == "Get a refund"
    assert ds_y.tests[0].persona == "Polite buyer"
    assert ds_y.tests[0].max_turns == 6

    pj = tmp_path / "goal.jsonl"
    pj.write_text(
        json.dumps({"id": "g1", "goal": "Get a refund", "max_turns": 4}) + "\n"
    )
    ds_j = load_dataset(pj, chat={"provider": "openai", "model": "m"}, target_id="j-id")
    assert isinstance(ds_j, ConversationDataset)
    assert ds_j.chat is not None
    assert ds_j.result_target_id == "j-id"
    assert ds_j.tests[0].goal == "Get a refund"
    assert ds_j.tests[0].max_turns == 4


def test_load_dataset_auto_detects_directory_turns_jsonl(tmp_path: Path):
    d = tmp_path / "conv_dir"
    d.mkdir()
    (d / "dataset.yaml").write_text(
        yaml.safe_dump({"name": "dir-conv", "target": CHAT, "append_only": True})
    )
    (d / "cases.jsonl").write_text(
        json.dumps(
            {
                "id": "c1",
                "turns": [{"role": "user", "content": "Hello"}],
                "metadata": META,
            }
        )
        + "\n"
    )
    ds = load_dataset(d, target_id="dir-tid")
    assert isinstance(ds, ConversationDataset)
    assert ds.append_only is True
    assert ds.chat is not None
    assert ds.result_target_id == "dir-tid"
    assert isinstance(ds.tests[0], ConversationTestCase)
    assert ds.tests[0].turns[0].content == "Hello"


def test_load_dataset_still_returns_dataset_for_single_turn(tmp_path: Path):
    p = tmp_path / "plain.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "name": "plain",
                "target": "http://localhost:8000/chat",
                "tests": [{"id": "t1", "input": "Hello"}],
            }
        )
    )
    ds = load_dataset(p)
    assert isinstance(ds, Dataset)
    assert not isinstance(ds, ConversationDataset)


# ---------------------------------------------------------------------------
# append_only compatibility with ConversationDataset
# ---------------------------------------------------------------------------


def test_append_only_check_and_lock_yaml_conversation_dataset(tmp_path: Path):
    p = tmp_path / "conv_ao.yaml"
    cases = [
        {
            "id": "c1",
            "turns": [{"role": "user", "content": "Hi"}],
            "metadata": dict(META),
        },
        {
            "id": "c2",
            "goal": "Resolve ticket",
            "max_turns": 6,
            "supersedes": "c1",
            "metadata": dict(META),
        },
    ]
    doc = {
        "name": "conv-ao",
        "target": "http://x/chat",
        "conversation": True,
        "append_only": True,
        "tests": cases,
    }
    p.write_text(yaml.safe_dump(doc))

    res, rec = ao.lock(p)
    assert res.ok and rec == ["c1", "c2"]

    chk = ao.check(p)
    assert chk.ok
    assert (chk.cases, chk.scored, chk.superseded) == (2, 1, 1)

    doc["tests"][0]["turns"][0]["content"] = "Edited"
    p.write_text(yaml.safe_dump(doc))
    edited = ao.check(p)
    assert [(prob.code, prob.id) for prob in edited.problems] == [("edited", "c1")]


def test_append_only_directory_conversation_dataset_check_lock_add(tmp_path: Path):
    d = tmp_path / "conv_dir_ao"
    d.mkdir()
    (d / "dataset.yaml").write_text(
        yaml.safe_dump(
            {"name": "conv-dir", "target": "http://x/chat", "append_only": True}
        )
    )
    first = {
        "id": "c1",
        "turns": [{"role": "user", "content": "Hello"}],
        "metadata": dict(META),
    }
    (d / "cases.jsonl").write_text(json.dumps(first) + "\n")

    res, rec = ao.lock(d)
    assert res.ok and rec == ["c1"]
    assert ao.check(d).ok

    second = {
        "id": "c2",
        "goal": "Book hotel",
        "max_turns": 5,
        "metadata": dict(META),
    }
    added, skipped, problems = ao.add(d, [second])
    assert (added, skipped, problems) == (["c2"], [], [])
    assert ao.check(d).ok
    ds = load_dataset(d)
    assert isinstance(ds, ConversationDataset)
    assert [t.id for t in ds.tests] == ["c1", "c2"]
