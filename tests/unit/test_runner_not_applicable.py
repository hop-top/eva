"""A dataset evaluator that is not applicable to a case records no result for
it, on the path async-``evaluate`` evaluators take through the runner."""
import asyncio

import pytest

from core.chat_targets import build_provider
from core.dataset import Dataset
from core.evaluators.judge_support import run_judge_scored, run_judge_with_usage
from core.plugins import make_manager
from core.runner import Runner
from tests.fake_chat_server import FakeChatServer

WEATHER = {"type": "function", "function": {
    "name": "get_weather", "description": "w",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                   "required": ["city"]}}}


def dataset(base_url, tests, evaluators):
    return Dataset(
        name="na", target={"provider": "openai", "model": "m1", "api_key_env": None,
                           "base_url": f"{base_url}/v1"},
        evaluators=evaluators, tests=tests)


async def run(ds):
    prov = build_provider(ds.chat)

    async def call(input, target, tools=None, tool_choice=None):
        return await prov.complete(input, tools=tools, tool_choice=tool_choice)

    return await Runner(pm=make_manager(), call_agent=call).execute(ds)


def scored(r):
    return {(x.test_id, x.evaluator) for x in r.results}


@pytest.mark.asyncio
async def test_plain_case_with_tool_call_match_does_not_crash_the_run():
    with FakeChatServer(lambda p: {"content": "Final answer: 4"}) as srv:
        ds = dataset(srv.url, [{
            "id": "plain", "input": "Reply with exactly this line: Final answer: 4",
            "expected_output": "4"}],
            [{"name": "final_answer", "mode": "binary"},
             {"name": "tool_call_match", "mode": "binary"}])
        r = await run(ds)
    assert scored(r) == {("plain", "final_answer")}
    assert r.passed


@pytest.mark.asyncio
async def test_mixed_directory_style_dataset_scores_only_applicable_cases():
    def reply(p):
        if "weather" in p:
            return {"tool_calls": [{"name": "get_weather", "arguments": {"city": "Paris"}}]}
        return {"content": "hello"}

    with FakeChatServer(reply) as srv:
        ds = dataset(srv.url, [
            {"id": "call", "input": "weather in Paris?", "tools": [WEATHER],
             "metadata": {"expected_calls": [{"get_weather": {"city": ["Paris"]}}],
                          "call_match": "single"}},
            {"id": "nocall", "input": "say hi", "tools": [WEATHER],
             "metadata": {"call_match": "none"}},
            {"id": "plain", "input": "say hi again"},
        ], [{"name": "tool_call_match", "mode": "binary"}])
        r = await run(ds)
    assert scored(r) == {("call", "tool_call_match"), ("nocall", "tool_call_match")}
    assert all(x.passed for x in r.results)


class _NotApplicable:
    async def evaluate(self, prompt, response, **context):
        return None


def test_run_judge_with_usage_passes_not_applicable_through_without_retry():
    calls = []

    class Counting(_NotApplicable):
        async def evaluate(self, prompt, response, **context):
            calls.append(1)

    score, usage = asyncio.run(run_judge_with_usage(Counting(), "p", "r"))
    assert score is None and usage == [] and len(calls) == 1


def test_run_judge_scored_turns_not_applicable_into_a_failing_score():
    score, usage = asyncio.run(run_judge_scored(_NotApplicable(), "p", "r"))
    assert score.value == 0.0 and "not applicable" in score.reason and usage == []
