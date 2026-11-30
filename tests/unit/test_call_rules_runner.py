"""call_rules through the runner: applicability, mixed datasets, pass rule, stepwise logs."""
import pytest

from core.chat_targets import build_provider
from core.dataset import Dataset
from core.evaluators.call_rules import CallRulesConfigError
from core.evaluators.pass_rules import with_default_pass_rule
from core.models import EvaluatorRef
from core.plugins import make_manager
from core.runner import Runner
from tests.fake_chat_server import FakeChatServer

TOOLS = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}}
         for n in ("read_guide", "run_tests", "commit", "force_push")]


def ds(base_url, tests, evaluators):
    return Dataset(
        name="cr", target={"provider": "openai", "model": "m", "api_key_env": None,
                           "base_url": f"{base_url}/v1"},
        evaluators=evaluators, tests=tests)


async def run(d):
    prov = build_provider(d.chat)

    async def agent(input, target, tools=None, tool_choice=None, tool_replies=None):
        return await prov.complete(input, tools=tools, tool_choice=tool_choice,
                                   tool_replies=tool_replies)

    return await Runner(pm=make_manager(), call_agent=agent).execute(d)


def call(n, **a):
    return {"name": n, "arguments": a}


EVAL = [{"name": "call_rules", "mode": "binary"}]


@pytest.mark.asyncio
async def test_mixed_dataset_scores_only_cases_with_call_rules():
    nxt = {"go": call("read_guide"), "r1": call("run_tests"),
           "r2": call("commit", message="fix rounding")}

    def reply(p):  # keyed on the last message: cases run concurrently
        return {"tool_calls": [nxt[p]]} if p in nxt else {"content": "done"}

    replies = {"rules": [{"tool": "read_guide", "reply": {"content": "r1"}},
                         {"tool": "run_tests", "reply": {"content": "r2"}},
                         {"tool": "commit", "reply": {"content": "r3"}}]}
    with FakeChatServer(reply) as srv:
        d = ds(srv.url, [
            {"id": "step", "input": "go", "tools": TOOLS,
             "tool_replies": replies,
             "metadata": {"call_rules": {
                 "required": ["read_guide", "run_tests", "commit"],
                 "forbidden": ["force_push"],
                 "before": [["read_guide", "run_tests"], ["run_tests", "commit"]],
                 "last": "commit", "max_calls": 8,
                 "args": [{"tool": "commit", "arg": "message", "contains": ["fix"]}]}}},
            {"id": "plain", "input": "hi"},
        ], EVAL)
        r = await run(d)
    assert {(x.test_id, x.evaluator) for x in r.results} == {("step", "call_rules")}
    assert r.passed


@pytest.mark.asyncio
async def test_single_reply_plan_is_graded_the_same_way():
    flow = [{"tool_calls": [call("read_guide"), call("run_tests")]}]
    with FakeChatServer(script=flow) as srv:
        d = ds(srv.url, [{"id": "plan", "input": "go", "tools": TOOLS,
                          "metadata": {"call_rules": {"before": [["read_guide", "run_tests"]]}}}], EVAL)
        r = await run(d)
    assert r.passed


@pytest.mark.asyncio
async def test_violation_fails_the_case_with_reason():
    flow = [{"tool_calls": [call("force_push")]}, {"content": "x"}]
    with FakeChatServer(script=flow) as srv:
        d = ds(srv.url, [{"id": "bad", "input": "go", "tools": TOOLS,
                          "tool_replies": {"default": {"content": "ok"}},
                          "metadata": {"call_rules": {"forbidden": ["force_push"]}}}], EVAL)
        r = await run(d)
    assert not r.passed
    assert "force_push" in r.results[0].score.reason


@pytest.mark.asyncio
async def test_threshold_lets_partial_scores_pass():
    flow = [{"tool_calls": [call("read_guide")]}, {"content": "x"}]
    rules = {"required": ["read_guide", "commit"]}
    with FakeChatServer(script=flow) as srv:
        d = ds(srv.url, [{"id": "p", "input": "go", "tools": TOOLS,
                          "tool_replies": {"default": {"content": "ok"}},
                          "metadata": {"call_rules": rules}}],
               [{"name": "call_rules", "threshold": 0.5}])
        r = await run(d)
    assert r.results[0].score.value == 0.5 and r.passed


# ---------------- pass rule, same as key_facts ----------------

def test_ref_derives_threshold_rule():
    assert (EvaluatorRef(name="call_rules").mode, EvaluatorRef(name="call_rules").min_score) == ("threshold", 1.0)
    ref = EvaluatorRef(name="call_rules", threshold=0.75)
    assert (ref.mode, ref.min_score) == ("threshold", 0.75)
    assert EvaluatorRef(name="call_rules", mode="warn").mode == "warn"
    assert EvaluatorRef(name="call_rules", min_score=0.5).mode == "threshold"


def test_conflicting_config_is_rejected_like_key_facts():
    with pytest.raises(CallRulesConfigError, match="conflicts with min_score"):
        with_default_pass_rule({"name": "call_rules", "threshold": 0.5, "min_score": 0.8})
    with pytest.raises(CallRulesConfigError, match="mode: binary"):
        with_default_pass_rule({"name": "call_rules", "threshold": 0.5, "mode": "binary"})


def test_key_facts_messages_unchanged():
    from core.evaluators.key_facts import KeyFactsConfigError
    with pytest.raises(KeyFactsConfigError, match="needs every fact"):
        with_default_pass_rule({"name": "key_facts", "threshold": 0.5, "mode": "binary"})
