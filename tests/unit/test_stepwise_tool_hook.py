"""Stepwise chat target with a tool hook: a real handler process sees every call."""
import asyncio
import json
import os
import sys
import time

import pytest

from core.chat_targets import ChatToolCall, build_provider
from core.dataset import ConversationDataset, Dataset
from core.tool_hook import ALLOW_ENV, ToolHook
from tests.fake_chat_server import FakeChatServer
from tests.unit.test_stepwise_run import REPLIES, TOOLS, Capture, call

HANDLER = '''
import json, os, sys
e = json.load(sys.stdin)
with open(sys.argv[1], "a") as f:
    f.write(json.dumps({**e, "cwd": os.getcwd()}) + "\\n")
name = e["payload"]["tool_name"]
mode = sys.argv[2]
if e["event"] == "PreToolUse" and name == "deploy" and mode != "watch":
    if mode == "block":
        print(json.dumps({"action": "block", "message": "run the tests first"})); sys.exit(2)
    if mode == "crash":
        print("boom", file=sys.stderr); sys.exit(7)
    if mode == "rewrite":
        print(json.dumps({"action": "rewrite", "rewrite": {}})); sys.exit(3)
    if mode == "badjson":
        print("not json"); sys.exit(0)
    if mode == "hang":
        import time; time.sleep(60)
    if mode == "bare2":
        print("usage: ...", file=sys.stderr); sys.exit(2)
if mode == "mixed":
    print(json.dumps({"action": "block", "message": "no"})); sys.exit(0)
if mode == "raise":
    raise KeyError("gate")
if e["event"] == "PostToolUse" and mode == "post2":
    print(json.dumps({"action": "block", "message": "too late"})); sys.exit(2)
if mode == "orphan":
    import subprocess
    subprocess.Popen(["sleep", "20"], start_new_session=True)
if e["event"] == "PreToolUse" and mode == "precontext":
    print(json.dumps({"action": "warn", "context": "NOTE: prod is frozen"})); sys.exit(1)
if e["event"] == "PostToolUse" and mode == "context":
    print(json.dumps({"action": "allow", "context": "NOTE: still red"}))
'''


@pytest.fixture
def hook(tmp_path, monkeypatch):
    monkeypatch.setenv(ALLOW_ENV, "1")
    script, seen = tmp_path / "h.py", tmp_path / "seen.jsonl"
    script.write_text(HANDLER)

    def argv(mode):
        return [sys.executable, str(script), str(seen), mode]
    argv.seen = lambda: [json.loads(x) for x in seen.read_text().splitlines()]
    return argv


def dataset(base_url, argv, tests=None, **extra):
    return Dataset(
        **extra, name="h", evaluators=[{"name": "x", "mode": "binary"}],
        target={"provider": "openai", "model": "m1", "api_key_env": None,
                "base_url": f"{base_url}/v1", "tool_hook": argv},
        tests=tests or [{"id": "c1", "input": "go", "tools": TOOLS, "tool_replies": REPLIES}])


async def play(ds):
    cap = Capture()
    from core.plugins import make_manager
    from core.runner import Runner
    prov = build_provider(ds.chat)

    async def agent(input, target, tools=None, tool_choice=None, tool_replies=None):
        return await prov.complete(input, tools=tools, tool_choice=tool_choice, tool_replies=tool_replies)
    pm = make_manager()
    pm.register(cap)
    return await Runner(pm=pm, call_agent=agent).execute(ds), cap.ctx


SCRIPT = [{"tool_calls": [call("deploy", env="dev")]}, {"tool_calls": [call("run_tests")]},
          {"tool_calls": [call("apply_fix")]}, {"content": "done"}]


@pytest.mark.asyncio
async def test_block_reaches_the_model_and_the_call_never_happened(hook):
    with FakeChatServer(script=SCRIPT) as srv:
        _, ctx = await play(dataset(srv.url, hook("block")))
        told = srv.requests[1]["body"]["messages"][-1]
    assert told["role"] == "tool" and told["content"] == "Error: Blocked by hook: run the tests first"
    # evaluators see only the calls that were made; refused ones come apart
    assert [e.tool_name for e in ctx["tool_events"]] == ["run_tests", "apply_fix"]
    assert ctx["tool_events"][0].result == "3 failed"
    (refused,) = ctx["blocked_tool_events"]
    assert refused.tool_name == "deploy" and refused.blocked
    assert refused.error == "Blocked by hook: run the tests first"
    assert [(e["event"], e["payload"]["tool_name"]) for e in hook.seen()][:3] == [
        ("PreToolUse", "deploy"), ("PreToolUse", "run_tests"), ("PostToolUse", "run_tests")]


@pytest.mark.asyncio
async def test_a_blocked_call_does_not_advance_the_reply_script(hook):
    replies = {"rules": [{"tool": "run_tests", "when": {"after": ["deploy"]}, "reply": {"content": "deployed"}},
                         {"tool": "run_tests", "reply": {"content": "not deployed"}}]}
    tests = [{"id": "c1", "input": "go", "tools": TOOLS, "tool_replies": {**replies, "default": {"content": "ok"}}}]
    with FakeChatServer(script=SCRIPT) as srv:
        _, ctx = await play(dataset(srv.url, hook("block"), tests))
    assert ctx["tool_events"][0].result == "not deployed"


@pytest.mark.asyncio
async def test_envelope_and_session(hook):
    for _ in range(2):
        with FakeChatServer(script=[{"tool_calls": [call("deploy", env="prod")]}, *SCRIPT[1:]]) as srv:
            await play(dataset(srv.url, hook("watch")))
    seen = hook.seen()
    assert seen[0]["payload"]["tool_input"] == {"env": "prod"}
    assert (seen[1]["event"], seen[1]["payload"]["error"]) == ("PostToolUseFailure", "permission denied")
    assert seen[3]["payload"]["tool_response"] == {"content": "3 failed"}
    assert len({e["session"]["id"] for e in seen[:6]}) == 1
    assert len({e["session"]["id"] for e in seen}) == 2  # one session per case run
    assert seen[0]["cwd"] == seen[0]["session"]["cwd"]


@pytest.mark.asyncio
async def test_context_is_appended_to_the_tool_result(hook):
    with FakeChatServer(script=SCRIPT) as srv:
        await play(dataset(srv.url, hook("context")))
        assert srv.requests[2]["body"]["messages"][-1]["content"] == "3 failed\n\nNOTE: still red"


@pytest.mark.asyncio
async def test_context_given_before_the_call_reaches_the_model(hook):
    with FakeChatServer(script=SCRIPT) as srv:
        await play(dataset(srv.url, hook("precontext")))
        assert srv.requests[2]["body"]["messages"][-1]["content"] == "3 failed\n\nNOTE: prod is frozen"


@pytest.mark.asyncio
async def test_a_missing_handler_script_is_not_a_block(hook, tmp_path):
    with FakeChatServer(script=SCRIPT) as srv:
        result, ctx = await play(dataset(srv.url, [sys.executable, str(tmp_path / "nope.py")]))
    assert ctx is None and "without a block decision" in str(result.results)


@pytest.mark.asyncio
async def test_timeout_also_stops_what_the_handler_started(hook, monkeypatch, tmp_path):
    pid_file = tmp_path / "pid"
    monkeypatch.setattr("core.tool_hook.TIMEOUT_S", 0.5)
    t0 = time.monotonic()
    with FakeChatServer(script=SCRIPT) as srv:
        result, _ = await play(dataset(srv.url, ["sh", "-c", f"sleep 20 & echo $! > {pid_file}; wait"]))
    assert "no answer after" in str(result.results) and time.monotonic() - t0 < 8
    assert_dies(int(pid_file.read_text()))


def assert_dies(pid):
    with pytest.raises(ProcessLookupError):
        for _ in range(100):  # until the system has reaped it
            os.kill(pid, 0)
            time.sleep(0.05)


@pytest.mark.asyncio
async def test_a_cancelled_run_leaves_no_handler_behind(tmp_path):
    pid_file = tmp_path / "pid"
    with ToolHook(["sh", "-c", f"sleep 20 & echo $! > {pid_file}; wait"]) as h:
        task = asyncio.create_task(h.before(ChatToolCall("deploy")))
        while not (pid_file.exists() and pid_file.read_text().strip()):
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert_dies(int(pid_file.read_text()))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, text", [
    ("bare2", "without a block decision"), ("raise", "exit 1 without a warn decision"),
    ("mixed", "exit 0 with a block decision"), ("post2", "cannot refuse a call already made"), ("orphan", "no answer after"), ("crash", "exit 7"), ("rewrite", "rewrite is not supported"), ("badjson", "not a JSON object")])
async def test_a_broken_hook_is_a_target_error_never_a_score(hook, mode, text, monkeypatch):
    if mode == "orphan":  # the handler is gone, a child in its own session holds the pipes
        monkeypatch.setattr("core.tool_hook.TIMEOUT_S", 1)
    with FakeChatServer(script=SCRIPT) as srv:
        result, ctx = await play(dataset(srv.url, hook(mode)))
    assert ctx is None
    assert "tool_hook" in str(result.results) and text in str(result.results)


@pytest.mark.asyncio
async def test_a_hanging_hook_times_out(hook, monkeypatch):
    monkeypatch.setattr("core.tool_hook.TIMEOUT_S", 0.5)
    with FakeChatServer(script=SCRIPT) as srv:
        result, _ = await play(dataset(srv.url, hook("hang")))
    assert "no answer after" in str(result.results)


def test_a_dataset_cannot_run_a_command_unless_the_operator_allows_it(hook, monkeypatch):
    monkeypatch.delenv(ALLOW_ENV)
    with pytest.raises(ValueError, match=ALLOW_ENV):
        build_provider(dataset("http://x", hook("block")).chat)


@pytest.mark.asyncio
async def test_arguments_that_are_not_json_reach_the_handler_as_text(hook):
    script = [{"tool_calls": [{"name": "deploy", "arguments": '{"env": prod'}]}, {"content": "done"}]
    with FakeChatServer(script=script) as srv:
        await play(dataset(srv.url, hook("watch")))
    first = hook.seen()[0]["payload"]
    assert first["tool_input"] == {} and first["tool_input_raw"] == '{"env": prod'


def test_a_case_the_hook_would_never_see_is_rejected(hook):
    with pytest.raises(ValueError, match="tool_replies"):
        dataset("http://x", hook("watch"), [{"id": "c1", "input": "go", "tools": TOOLS}])
    dataset("http://x", hook("watch"), [{"id": "c1", "input": "no tools at all"}])
    dataset("http://x", hook("watch"), [  # superseded: kept in the file, never run
        {"id": "old", "input": "go", "tools": TOOLS},
        {"id": "new", "input": "go", "tools": TOOLS, "tool_replies": REPLIES, "supersedes": "old"}], append_only=True)


def test_a_conversation_dataset_cannot_have_a_hook(hook):
    target = {"provider": "openai", "model": "m1", "base_url": "http://x/v1"}
    data = {"name": "conv", "evaluators": [{"name": "x"}],
            "tests": [{"id": "c1", "turns": [{"role": "user", "content": "hi"}]}]}
    ConversationDataset(**data, target=target)
    with pytest.raises(ValueError, match="conversation"):
        ConversationDataset(**data, target={**target, "tool_hook": hook("watch")})


@pytest.mark.parametrize("argv", [[], "cmd", [""], [1]])
def test_tool_hook_must_be_an_argv_list(argv):
    with pytest.raises(ValueError):
        dataset("http://x", argv)
