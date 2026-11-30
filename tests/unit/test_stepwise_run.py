"""Stepwise chat target: the model sees scripted tool replies and continues."""
import json

import pytest

from core.chat_targets import build_provider
from core.dataset import Dataset
from core.models import Score
from core.plugins import EvaPlugin, EvaSpec, make_manager
from core.runner import Runner
from core.storage import SqliteStorage
from tests.fake_chat_server import FakeChatServer

TOOLS = [
    {"type": "function", "function": {"name": n, "description": n,
                                      "parameters": {"type": "object", "properties": {}}}}
    for n in ("run_tests", "apply_fix", "deploy")
]
REPLIES = {
    "max_steps": 8,
    "rules": [
        {"tool": "run_tests", "when": {"nth": 1}, "reply": {"content": "3 failed"}},
        {"tool": "run_tests", "when": {"after": ["apply_fix"]}, "reply": {"content": "all passed"}},
        {"tool": "deploy", "when": {"arg_contains": {"env": "prod"}},
         "reply": {"error": "permission denied"}},
    ],
    "default": {"content": "ok"},
}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("EVA_TEST_KEY", "k")


def call(name, **args):
    return {"name": name, "arguments": args}


class Capture(EvaPlugin):
    def __init__(self):
        self.ctx = None

    @EvaSpec.hook_impl
    def run_eval(self, response, context):
        self.ctx = {**context, "response": response}
        return Score(value=1.0)


def dataset(base_url, provider="openai", tests=None, **extra):
    target = {"provider": provider, "model": "m1",
              "api_key_env": "EVA_TEST_KEY" if provider == "anthropic" else None,
              "base_url": f"{base_url}/v1" if provider == "openai" else base_url}
    tests = tests or [{"id": "c1", "input": "fix it", "tools": TOOLS, "tool_replies": REPLIES}]
    return Dataset(name="sw", target=target, evaluators=[{"name": "x", "mode": "binary"}],
                   tests=tests, **extra)


async def run(ds, storage=None, **kw):
    prov = build_provider(ds.chat)

    async def agent(input, target, tools=None, tool_choice=None, tool_replies=None):
        return await prov.complete(input, tools=tools, tool_choice=tool_choice,
                                   tool_replies=tool_replies)

    cap = Capture()
    pm = make_manager()
    pm.register(cap)
    r = await Runner(pm=pm, call_agent=agent, storage=storage).execute(ds, **kw)
    return r, cap.ctx


FIX_FLOW = [
    {"tool_calls": [call("run_tests")]},
    {"tool_calls": [call("apply_fix"), call("run_tests")]},
    {"content": "fixed and verified"},
]


@pytest.mark.asyncio
async def test_loop_ends_on_a_text_reply_and_that_text_is_the_response():
    with FakeChatServer(script=FIX_FLOW) as srv:
        r, ctx = await run(dataset(srv.url))
    assert len(srv.requests) == 3
    assert ctx["stop_reason"] == "no_tool_call"
    assert r.cases[0].passed and ctx["response"] == "fixed and verified"


@pytest.mark.asyncio
async def test_openai_receives_assistant_turn_and_tool_messages():
    with FakeChatServer(script=FIX_FLOW) as srv:
        await run(dataset(srv.url))
    first, second, third = (q["body"]["messages"] for q in srv.requests)
    assert first == [{"role": "user", "content": "fix it"}]
    asst = second[1]
    assert asst["role"] == "assistant" and asst["tool_calls"][0]["function"]["name"] == "run_tests"
    assert second[2] == {"role": "tool", "tool_call_id": asst["tool_calls"][0]["id"],
                         "content": "3 failed"}
    # second turn: two calls, two tool messages, in call order, ids paired
    asst2 = third[3]
    ids = [c["id"] for c in asst2["tool_calls"]]
    assert [m["tool_call_id"] for m in third[4:]] == ids
    assert [m["content"] for m in third[4:]] == ["ok", "all passed"]
    assert all("tools" in q["body"] for q in srv.requests)


@pytest.mark.asyncio
async def test_anthropic_receives_tool_use_and_one_user_message_of_tool_results():
    with FakeChatServer(script=FIX_FLOW) as srv:
        await run(dataset(srv.url, provider="anthropic"))
    assert len(srv.requests) == 3
    third = srv.requests[2]["body"]["messages"]
    assert [m["role"] for m in third] == ["user", "assistant", "user", "assistant", "user"]
    uses = third[3]["content"]
    assert [b["type"] for b in uses] == ["tool_use", "tool_use"]
    assert uses[0]["input"] == {}
    results = third[4]["content"]
    assert [b["type"] for b in results] == ["tool_result", "tool_result"]
    assert [b["tool_use_id"] for b in results] == [u["id"] for u in uses]
    assert [b["content"] for b in results] == ["ok", "all passed"]
    assert "is_error" not in results[0]
    assert "system" not in srv.requests[2]["body"]


@pytest.mark.asyncio
async def test_error_reply_shape_per_provider():
    flow = [{"tool_calls": [call("deploy", env="prod")]}, {"content": "blocked"}]
    with FakeChatServer(script=flow) as srv:
        await run(dataset(srv.url))
    tool_msg = srv.requests[1]["body"]["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["content"] == "Error: permission denied"
    with FakeChatServer(script=flow) as srv:
        await run(dataset(srv.url, provider="anthropic"))
    block = srv.requests[1]["body"]["messages"][-1]["content"][0]
    assert block["is_error"] is True and block["content"] == "permission denied"


@pytest.mark.asyncio
async def test_max_steps_caps_model_turns():
    spec = {**REPLIES, "max_steps": 3}
    t = [{"id": "c1", "input": "go", "tools": TOOLS, "tool_replies": spec}]
    with FakeChatServer(script=[{"tool_calls": [call("run_tests")]}]) as srv:
        r, ctx = await run(dataset(srv.url, tests=t))
    assert len(srv.requests) == 3
    assert ctx["stop_reason"] == "max_steps" and ctx["response"] == ""
    assert len(ctx["tool_events"]) == 3


@pytest.mark.asyncio
async def test_log_holds_every_call_in_order_with_reply_and_indexes():
    with FakeChatServer(script=FIX_FLOW) as srv:
        _, ctx = await run(dataset(srv.url))
    ev = ctx["tool_events"]
    assert [e.tool_name for e in ev] == ["run_tests", "apply_fix", "run_tests"]
    assert [e.step_index for e in ev] == [0, 1, 2]
    assert [e.turn_index for e in ev] == [0, 1, 1]
    assert [e.result for e in ev] == ["3 failed", "ok", "all passed"]


@pytest.mark.asyncio
async def test_error_reply_is_logged_as_error():
    flow = [{"tool_calls": [call("deploy", env="prod")]}, {"content": "blocked"}]
    with FakeChatServer(script=flow) as srv:
        _, ctx = await run(dataset(srv.url))
    assert ctx["tool_events"][0].error == "permission denied"
    assert ctx["tool_events"][0].result is None


@pytest.mark.asyncio
async def test_without_tool_replies_exactly_one_call_is_made():
    t = [{"id": "c1", "input": "fix it", "tools": TOOLS}]
    with FakeChatServer(script=[{"tool_calls": [call("run_tests"), call("apply_fix")]},
                                {"content": "never asked"}]) as srv:
        _, ctx = await run(dataset(srv.url, tests=t))
    assert len(srv.requests) == 1
    assert [e.step_index for e in ctx["tool_events"]] == [0, 1]
    assert [e.result for e in ctx["tool_events"]] == [None, None]
    assert ctx.get("stop_reason") is None


@pytest.mark.asyncio
async def test_usage_and_latency_accumulate_across_steps():
    with FakeChatServer(script=FIX_FLOW) as srv:
        ds = dataset(srv.url)
        res = await build_provider(ds.chat).complete(
            "fix it", tools=TOOLS, tool_replies=ds.tests[0].tool_replies)
    assert res.usage == {"prompt_tokens": 21, "completion_tokens": 15, "total_tokens": 36}
    assert res.latency_ms is not None and res.stop_reason == "no_tool_call"
    assert res.text == "fixed and verified"


@pytest.mark.asyncio
async def test_stored_run_holds_replies_stop_reason_and_summed_usage():
    from core.query import get_invocation_detail, list_invocations

    st = SqliteStorage("sqlite:///:memory:")
    with FakeChatServer(script=FIX_FLOW) as srv:
        await run(dataset(srv.url), storage=st)
    inv = list_invocations(st)[0]
    d = get_invocation_detail(st, inv.invocation_id)
    assert json.loads(d["invocation"].metadata_json)["stop_reason"] == "no_tool_call"
    assert [t.tool_name for t in d["tool_calls"]] == ["run_tests", "apply_fix", "run_tests"]
    assert [t.turn_index for t in d["tool_calls"]] == [0, 1, 1]
    results = {a.artifact_id: a.json_content for a in d["artifacts"]}
    assert [results[t.result_artifact_id] for t in d["tool_calls"]] == ["3 failed", "ok", "all passed"]
    assert len(d["usage_records"]) == 1 and d["usage_records"][0].total_tokens == 36


@pytest.mark.asyncio
async def test_error_reply_stored_as_error_status():
    from core.query import get_invocation_detail, list_invocations

    st = SqliteStorage("sqlite:///:memory:")
    flow = [{"tool_calls": [call("deploy", env="prod")]}, {"content": "blocked"}]
    with FakeChatServer(script=flow) as srv:
        await run(dataset(srv.url), storage=st)
    d = get_invocation_detail(st, list_invocations(st)[0].invocation_id)
    assert d["tool_calls"][0].status == "error"
    assert d["tool_calls"][0].error_text == "permission denied"


def by_prompt(p):
    # "fix it" = the request (model asks for a tool); anything else = a tool result
    return {"tool_calls": [call("run_tests")]} if p == "fix it" else {"content": "done"}


@pytest.mark.asyncio
async def test_repeat_runs_the_full_loop_per_attempt():
    with FakeChatServer(by_prompt) as srv:
        r, _ = await run(dataset(srv.url), repeat=2)
    assert len(srv.requests) == 4
    # each attempt restarts the script: first run_tests call gets "3 failed" again
    last = [q["body"]["messages"][-1]["content"] for q in srv.requests]
    assert sorted(last) == ["3 failed", "3 failed", "fix it", "fix it"]


@pytest.mark.asyncio
async def test_target_error_at_a_later_step_is_the_cases_target_error():
    flow = [{"tool_calls": [call("run_tests")]}, {"status": 500, "error": "down"}]
    with FakeChatServer(script=flow) as srv:
        r, _ = await run(dataset(srv.url))
    assert not r.cases[0].passed
    assert any(x.evaluator == "target" and "target error" in (x.score.reason or "") for x in r.results)


@pytest.mark.asyncio
async def test_preflight_gated_dataset_with_a_stepwise_case_still_runs():
    t = [{"id": "c1", "input": "fix it", "tools": TOOLS, "tool_replies": REPLIES,
          "metadata": {"category": "a"}}]
    with FakeChatServer(by_prompt) as srv:
        r, _ = await run(dataset(srv.url, tests=t, preflight={"per_category": 1}))
    assert not r.stopped_early and r.cases[0].passed
    assert len(srv.requests) == 2


@pytest.mark.asyncio
async def test_stepwise_log_feeds_tool_call_match_unchanged():
    from core.evaluators.tool_call_match import ToolCallMatchEvaluator

    with FakeChatServer(script=FIX_FLOW) as srv:
        _, ctx = await run(dataset(srv.url))
    expected = [{"run_tests": {}}, {"apply_fix": {}}, {"run_tests": {}}]
    score = ToolCallMatchEvaluator(match="ordered").check(ctx["tool_events"], expected)
    assert score.value == 1.0


def test_anthropic_merges_same_role_block_lists_without_flattening():
    from core.chat_targets import ChatTarget, build_provider

    prov = build_provider(ChatTarget(provider="anthropic", model="m", api_key_env="EVA_TEST_KEY"))
    blocks = [{"type": "tool_result", "tool_use_id": "t", "content": "r"}]
    _, _, payload = prov.build_messages_request([
        {"role": "user", "content": "q"},
        {"role": "user", "content": blocks},
    ])
    assert payload["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "q"}, *blocks]}]


@pytest.mark.asyncio
async def test_tool_choice_is_sent_on_the_first_turn_only():
    t = [{"id": "c1", "input": "fix it", "tools": TOOLS, "tool_choice": "required",
          "tool_replies": REPLIES}]
    with FakeChatServer(script=FIX_FLOW) as srv:
        await run(dataset(srv.url, tests=t))
    assert [q["body"].get("tool_choice") for q in srv.requests] == ["required", None, None]
