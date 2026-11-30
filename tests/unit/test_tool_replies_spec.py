"""tool_replies: schema validation at load, reply matching rules."""
import json

import pytest
from pydantic import ValidationError

from core.dataset import Dataset, EvaTestCase, case_hash, load_dataset
from core.models import ConversationTestCase
from core.tool_replies import ReplyScript, ToolReplies

TOOLS = [
    {"type": "function", "function": {"name": n, "parameters": {"type": "object"}}}
    for n in ("run_tests", "apply_fix", "deploy", "send_message")
]


def case(replies, tools=TOOLS, **kw):
    return EvaTestCase(id="c", input="q", tools=tools, tool_replies=replies, **kw)


def script(**kw):
    return ReplyScript(ToolReplies.model_validate(kw))


def call(name, **args):
    from core.chat_targets import ChatToolCall
    return ChatToolCall(name=name, args=args)


# ---------------- validation ----------------

def test_valid_block_loads_with_defaults():
    c = case({"rules": [{"tool": "run_tests", "reply": {"content": "ok"}}]})
    assert c.tool_replies.max_steps == 8 and c.tool_replies.default is None


@pytest.mark.parametrize("bad, text", [
    ({"max_steps": 0}, "max_steps"),
    ({"bogus": 1}, "bogus"),
    ({"rules": [{"tool": "run_tests", "reply": {"content": "x"}, "oops": 1}]}, "oops"),
    ({"rules": [{"tool": "nope", "reply": {"content": "x"}}]}, "nope"),
    ({"rules": [{"tool": "run_tests", "when": {"nth": 0}, "reply": {"content": "x"}}]}, "nth"),
    ({"rules": [{"tool": "run_tests", "when": {"zzz": 1}, "reply": {"content": "x"}}]}, "zzz"),
    ({"rules": [{"tool": "run_tests", "when": {"after": ["ghost"]}, "reply": {"content": "x"}}]}, "ghost"),
    ({"rules": [{"tool": "run_tests", "reply": {}}]}, "content"),
    ({"rules": [{"tool": "run_tests", "reply": {"content": "x", "error": "y"}}]}, "content"),
    ({"rules": [{"tool": "run_tests"}]}, "reply"),
    ({"default": {"content": "x", "extra": 1}}, "extra"),
])
def test_invalid_blocks_are_configuration_errors(bad, text):
    with pytest.raises(ValidationError) as e:
        case(bad)
    assert text in str(e.value)


def test_tool_replies_requires_tools():
    with pytest.raises(ValidationError, match="tool_replies requires tools"):
        EvaTestCase(id="c", input="q", tool_replies={"default": {"content": "x"}})


def test_conversation_case_rejects_tool_replies():
    with pytest.raises(ValidationError, match="tool_replies is not supported"):
        ConversationTestCase.model_validate(
            {"id": "c", "turns": [], "tools": TOOLS, "tool_replies": {}})


def test_url_target_rejects_tool_replies():
    with pytest.raises(ValidationError, match="chat target"):
        Dataset(name="d", target="http://x", tests=[case({"default": {"content": "x"}})])


def test_case_hash_unchanged_without_tool_replies_and_changes_with():
    plain = EvaTestCase(id="c", input="q", tools=TOOLS)
    assert case_hash(plain) == case_hash({"id": "c", "input": "q", "tools": TOOLS})
    assert case_hash(case({"default": {"content": "x"}})) != case_hash(plain)


BLOCK = {"max_steps": 3, "default": {"content": "ok"},
         "rules": [{"tool": "run_tests", "when": {"nth": 1}, "reply": {"error": "boom"}}]}


def test_yaml_dataset_loads_tool_replies(tmp_path):
    import yaml
    p = tmp_path / "d.yaml"
    p.write_text(yaml.safe_dump({
        "name": "d", "target": {"provider": "openai", "model": "m"},
        "tests": [{"id": "c", "input": "q", "tools": TOOLS, "tool_replies": BLOCK}]}))
    ds = load_dataset(p)
    assert ds.tests[0].tool_replies.max_steps == 3


def test_jsonl_and_directory_datasets_load_tool_replies(tmp_path):
    row = {"id": "c", "input": "q", "tools": TOOLS, "tool_replies": BLOCK}
    f = tmp_path / "d.jsonl"
    f.write_text(json.dumps(row) + "\n")
    chat = {"provider": "openai", "model": "m"}
    assert load_dataset(f, chat=chat).tests[0].tool_replies.max_steps == 3
    d = tmp_path / "dir"
    d.mkdir()
    (d / "a.jsonl").write_text(json.dumps(row) + "\n")
    (d / "dataset.yaml").write_text("name: x\ntarget: {provider: openai, model: m}\n")
    assert load_dataset(d).tests[0].tool_replies.rules[0].tool == "run_tests"


def test_invalid_directory_row_names_file_and_line(tmp_path):
    d = tmp_path / "dir"
    d.mkdir()
    bad = {"id": "c", "input": "q", "tools": TOOLS, "tool_replies": {"max_steps": 0}}
    (d / "a.jsonl").write_text(json.dumps(bad) + "\n")
    (d / "dataset.yaml").write_text("name: x\ntarget: {provider: openai, model: m}\n")
    with pytest.raises(ValueError, match=r"a\.jsonl:1"):
        load_dataset(d)


# ---------------- matching ----------------

def test_first_matching_rule_wins_top_to_bottom():
    s = script(rules=[
        {"tool": "send_message", "reply": {"content": "first"}},
        {"tool": "send_message", "reply": {"content": "second"}},
    ])
    assert s.reply_for(call("send_message")).text == "first"


def test_nth_counts_calls_to_that_tool_one_based():
    s = script(rules=[
        {"tool": "run_tests", "when": {"nth": 1}, "reply": {"content": "red"}},
        {"tool": "run_tests", "when": {"nth": 2}, "reply": {"content": "green"}},
    ], default={"content": "other"})
    got = [s.reply_for(call("run_tests")).text for _ in range(3)]
    assert got == ["red", "green", "other"]


def test_nth_ignores_calls_to_other_tools():
    s = script(rules=[{"tool": "run_tests", "when": {"nth": 1}, "reply": {"content": "red"}}])
    s.reply_for(call("deploy"))
    assert s.reply_for(call("run_tests")).text == "red"


def test_after_needs_every_listed_tool_called_earlier():
    s = script(rules=[
        {"tool": "run_tests", "when": {"after": ["apply_fix", "deploy"]},
         "reply": {"content": "green"}},
    ], default={"content": "red"})
    assert s.reply_for(call("run_tests")).text == "red"
    s.reply_for(call("apply_fix"))
    assert s.reply_for(call("run_tests")).text == "red"  # deploy still missing
    s.reply_for(call("deploy"))
    assert s.reply_for(call("run_tests")).text == "green"


def test_after_counts_earlier_calls_of_the_same_turn():
    s = script(rules=[{"tool": "run_tests", "when": {"after": ["apply_fix"]},
                       "reply": {"content": "green"}}], default={"content": "red"})
    assert [s.reply_for(call("apply_fix")).text, s.reply_for(call("run_tests")).text] == ["red", "green"]


def test_arg_contains_is_case_insensitive_substring_on_string_args():
    s = script(rules=[{"tool": "deploy", "when": {"arg_contains": {"env": "prod"}},
                       "reply": {"error": "denied"}}], default={"content": "ok"})
    assert s.reply_for(call("deploy", env="PRODUCTION-eu")).is_error
    assert s.reply_for(call("deploy", env="staging")).text == "ok"
    assert s.reply_for(call("deploy", env=3)).text == "ok"  # not a string
    assert s.reply_for(call("deploy")).text == "ok"  # absent


def test_when_keys_combine_with_and():
    s = script(rules=[{"tool": "deploy", "when": {"nth": 2, "arg_contains": {"env": "prod"}},
                       "reply": {"content": "both"}}], default={"content": "no"})
    assert s.reply_for(call("deploy", env="prod")).text == "no"   # nth 1
    assert s.reply_for(call("deploy", env="dev")).text == "no"    # nth 2, wrong arg
    assert s.reply_for(call("deploy", env="prod")).text == "no"   # nth 3


def test_default_reply_and_missing_default_error():
    s = script(default={"content": "ok"})
    assert s.reply_for(call("deploy")).text == "ok"
    miss = script(rules=[{"tool": "deploy", "when": {"nth": 5}, "reply": {"content": "x"}}])
    r = miss.reply_for(call("deploy"))
    assert r.is_error and r.text == "unknown tool or no reply scripted"


def test_content_may_be_any_json_value_serialised():
    s = script(rules=[{"tool": "run_tests", "reply": {"content": {"failed": 3, "names": ["a"]}}}])
    assert json.loads(s.reply_for(call("run_tests")).text) == {"failed": 3, "names": ["a"]}


def test_scripts_do_not_share_state():
    spec = ToolReplies.model_validate({"rules": [
        {"tool": "run_tests", "when": {"nth": 1}, "reply": {"content": "red"}}]})
    assert ReplyScript(spec).reply_for(call("run_tests")).text == "red"
    assert ReplyScript(spec).reply_for(call("run_tests")).text == "red"
