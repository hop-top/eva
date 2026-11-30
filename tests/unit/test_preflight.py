"""Preflight gate: selection, order, stop rules, breaker, validation."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from core.chat_targets import build_provider
from core.dataset import ConversationDataset, Dataset, load_dataset
from core.plugins import make_manager
from core.preflight import PreflightConfig, select_preflight
from core.runner import Runner
from core.storage import SqliteStorage
from tests.fake_chat_server import FakeChatServer

BAD = "BAD"  # prompt marker: wrong answer
ERR = "ERR"  # prompt marker: HTTP 500 (target error)


def case(cid, cat=None, flag=False, **md):
    meta = dict(md)
    if cat:
        meta["category"] = cat
    if flag:
        meta["preflight"] = True
    return {"id": cid, "input": cid, "metadata": meta}


def reply(prompt):
    if ERR in prompt:
        return {"status": 500, "error": "boom"}
    return {"content": "nope" if BAD in prompt else "ok"}


def make_ds(base_url, tests, preflight=None, **kw):
    return Dataset(
        name="d", target_id="m1",
        target={"provider": "openai", "model": "m1", "api_key_env": None,
                "base_url": f"{base_url}/v1"},
        evaluators=[{"name": "contains", "substring": "ok"}],
        tests=tests, preflight=preflight, **kw)


async def run(ds, storage=None, repeat=1, concurrency=1):
    prov = build_provider(ds.chat)

    async def call(input, target, tools=None, tool_choice=None):
        return await prov.complete(input, tools=tools, tool_choice=tool_choice)

    return await Runner(
        pm=make_manager(), call_agent=call, storage=storage,
        concurrency=concurrency,
    ).execute(ds, repeat=repeat)


def called(srv):
    return [r["body"]["messages"][-1]["content"] for r in srv.requests]


def ids(tests):
    return [t.id for t in tests]


# ---------------- selection ----------------

def T(tests):
    return Dataset(name="d", target="http://x", tests=tests).tests


def test_first_n_per_category_in_dataset_order():
    tests = T([case("a1", "a"), case("b1", "b"), case("a2", "a"),
               case("a3", "a"), case("b2", "b")])
    assert ids(select_preflight(tests, PreflightConfig(per_category=2))) == [
        "a1", "b1", "a2", "b2"]


def test_flagged_cases_win_over_first_n():
    tests = T([case("a1", "a"), case("a2", "a"), case("a3", "a", flag=True),
               case("b1", "b"), case("b2", "b")])
    assert ids(select_preflight(tests, PreflightConfig(per_category=1))) == [
        "a3", "b1"]


def test_uncategorised_cases_form_one_group():
    tests = T([case("x1"), case("x2"), case("x3"), case("a1", "a")])
    assert ids(select_preflight(tests, PreflightConfig(per_category=2))) == [
        "x1", "x2", "a1"]


def test_flag_must_be_true_not_truthy():
    tests = T([{"id": "a1", "input": "q", "metadata": {"category": "a", "preflight": "yes"}},
               case("a2", "a")])
    assert ids(select_preflight(tests, PreflightConfig(per_category=1))) == ["a1"]


@pytest.mark.asyncio
async def test_selection_applies_after_narrowing():
    # the CLI narrows ds.tests (--missing/--category/--limit) before the run:
    # only the narrowed cases can be preflight cases
    with FakeChatServer(reply) as srv:
        ds = make_ds(srv.url, [case("a3", "a"), case("b2", "b")],
                     {"per_category": 1})
        r = await run(ds)
    assert r.preflight.cases == ["a3", "b2"]
    assert r.not_run == 0


# ---------------- order, no double runs ----------------

@pytest.mark.asyncio
async def test_preflight_cases_run_first_and_once():
    tests = [case("a1", "a"), case("a2", "a"), case("a3", "a", flag=True),
             case("b1", "b"), case("b2", "b")]
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 1}))
        assert called(srv) == ["a3", "b1", "a1", "a2", "b2"]
    assert not r.stopped_early
    assert [c.test_id for c in r.cases] == ["a3", "b1", "a1", "a2", "b2"]
    assert r.preflight.cases == ["a3", "b1"]


@pytest.mark.asyncio
async def test_repeat_runs_each_preflight_attempt_and_gate_reads_case_pass():
    # a1 passes 1 of 2 attempts: case-level fail; ratio 0/1 < 0.5 -> stop
    seen = {"n": 0}

    def flaky(prompt):
        if prompt == "a1":
            seen["n"] += 1
            return {"content": "ok" if seen["n"] == 1 else "nope"}
        return {"content": "ok"}

    with FakeChatServer(flaky) as srv:
        ds = make_ds(srv.url, [case("a1", "a"), case("a2", "a")],
                     {"per_category": 1})
        r = await run(ds, repeat=2)
        assert called(srv) == ["a1", "a1"]
    assert r.stop_reason == "preflight_ratio"
    assert r.preflight.per_category["a"].total == 1
    assert r.preflight.per_category["a"].passed == 0


# ---------------- ratio gate ----------------

@pytest.mark.asyncio
async def test_ratio_below_minimum_stops_without_calling_the_rest():
    tests = [case("a1", "a"), case("a2", "a"), case("b1", "b"),
             case("a3", "a"), case("b2", "b")]
    tests[0]["input"] = f"a1 {BAD}"
    tests[1]["input"] = f"a2 {BAD}"
    tests[2]["input"] = f"b1 {BAD}"
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 2}))
        assert called(srv) == [f"a1 {BAD}", f"a2 {BAD}", f"b1 {BAD}", "b2"]
    assert r.stopped_early and r.stop_reason == "preflight_ratio"
    assert r.not_run == 1 and r.not_run_by_category == {"a": 1}  # a3
    assert r.passed is False
    assert r.preflight.pass_ratio == 0.25


@pytest.mark.asyncio
async def test_ratio_equal_to_minimum_continues():
    tests = [case("a1", "a"), case("a2", "a"), case("a3", "a")]
    tests[1]["input"] = f"a2 {BAD}"
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 2, "min_pass_ratio": 0.5}))
        assert len(srv.requests) == 3
    assert not r.stopped_early


@pytest.mark.asyncio
async def test_unscored_preflight_cases_are_left_out_of_the_ratio():
    tests = [case("a1", "a"), case("a2", "a")]
    with FakeChatServer(reply) as srv:
        ds = make_ds(srv.url, tests, {"per_category": 2})
        ds = ds.model_copy(update={"evaluators": [
            {"name": "exact_match", "mode": "binary"}]})  # no expected_output: N/A
        r = await run(ds)
    assert r.preflight.pass_ratio is None
    assert not r.stopped_early


# ---------------- category zero ----------------

def zero_cat_tests():
    tests = [case("a1", "a"), case("a2", "a"), case("b1", "b"), case("b2", "b"),
             case("b3", "b"), case("a3", "a")]
    tests[2]["input"] = f"b1 {BAD}"
    tests[3]["input"] = f"b2 {BAD}"
    tests[4]["input"] = f"b3 {BAD}"
    return tests  # preflight a1 a2 b1 b2: ratio 0.5, b all failed


@pytest.mark.asyncio
async def test_category_zero_skip_drops_that_categorys_rest_and_continues():
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, zero_cat_tests(), {"per_category": 2}))
        assert called(srv) == ["a1", "a2", f"b1 {BAD}", f"b2 {BAD}", "a3"]
    assert not r.stopped_early
    assert r.skipped_categories == ["b"]
    assert r.not_run == 1 and r.not_run_by_category == {"b": 1}
    assert r.preflight.failed_categories == ["b"]


@pytest.mark.asyncio
async def test_category_zero_stop_stops_the_run():
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(
            srv.url, zero_cat_tests(),
            {"per_category": 2, "on_category_zero": "stop"}))
        assert len(srv.requests) == 4
    assert r.stopped_early and r.stop_reason == "preflight_category"
    assert r.not_run == 2


@pytest.mark.asyncio
async def test_category_zero_ignore_runs_everything():
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(
            srv.url, zero_cat_tests(),
            {"per_category": 2, "on_category_zero": "ignore"}))
        assert len(srv.requests) == 6
    assert not r.stopped_early and r.skipped_categories == [] and r.not_run == 0


@pytest.mark.asyncio
async def test_ratio_stop_takes_priority_over_category_action():
    tests = [case("a1", "a"), case("b1", "b")]
    tests[0]["input"] = f"a1 {BAD}"
    tests[1]["input"] = f"b1 {BAD}"
    tests += [case("a2", "a")]
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 1}))
    assert r.stop_reason == "preflight_ratio" and r.skipped_categories == []


# ---------------- target-error breaker ----------------

@pytest.mark.asyncio
async def test_breaker_stops_in_preflight():
    tests = [case(f"c{i}", "a") for i in range(6)]
    for t in tests:
        t["input"] += f" {ERR}"
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 5,
                                               "max_consecutive_target_errors": 3}))
        assert len(srv.requests) == 3
    assert r.stop_reason == "target_errors" and r.not_run == 3


@pytest.mark.asyncio
async def test_breaker_stops_in_main_phase_and_counts_across_phases():
    tests = [case("a1", "a"), case("a2", "a"), case("a3", "a"), case("a4", "a"),
             case("a5", "a"), case("a6", "a")]
    for t in tests[1:5]:
        t["input"] += f" {ERR}"
    # preflight: a1 ok; main: a2 err, a3 err, a4 err -> stop before a5
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 1,
                                               "max_consecutive_target_errors": 3}))
        assert len(srv.requests) == 4
    assert r.stop_reason == "target_errors"
    assert [c.test_id for c in r.cases] == ["a1", "a2", "a3", "a4"]


@pytest.mark.asyncio
async def test_wrong_answer_resets_the_breaker():
    tests = [case("a1", "a"), case("a2", "a"), case("a3", "a"), case("a4", "a"),
             case("a5", "a"), case("a6", "a")]
    tests[1]["input"] += f" {ERR}"
    tests[2]["input"] += f" {ERR}"
    tests[3]["input"] += f" {BAD}"   # wrong answer, not a target error
    tests[4]["input"] += f" {ERR}"
    tests[5]["input"] += f" {ERR}"
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 1,
                                               "max_consecutive_target_errors": 3}))
        assert len(srv.requests) == 6
    assert not r.stopped_early


@pytest.mark.asyncio
async def test_empty_reply_is_a_wrong_answer_not_a_target_error():
    tests = [case(f"c{i}", "a") for i in range(5)]

    def empty(prompt):
        return {"content": ""}

    with FakeChatServer(empty) as srv:
        r = await run(make_ds(srv.url, tests, {
            "per_category": 5, "min_pass_ratio": 0.0,
            "max_consecutive_target_errors": 2}))
        assert len(srv.requests) == 5
    assert r.stop_reason is None  # breaker never tripped


@pytest.mark.asyncio
async def test_case_with_one_good_attempt_does_not_count_as_errored():
    n = {}

    def flaky(prompt):
        n[prompt] = n.get(prompt, 0) + 1
        return {"status": 500} if n[prompt] == 1 else {"content": "ok"}

    tests = [case(f"c{i}", "a") for i in range(4)]
    with FakeChatServer(flaky) as srv:
        r = await run(make_ds(srv.url, tests, {
            "per_category": 4, "min_pass_ratio": 0.0,
            "max_consecutive_target_errors": 2}), repeat=2)
        assert len(srv.requests) == 8
    assert r.stop_reason is None


@pytest.mark.asyncio
async def test_breaker_with_concurrency_stops_between_waves():
    tests = [case(f"c{i}", "a") for i in range(8)]
    for t in tests:
        t["input"] += f" {ERR}"
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests, {"per_category": 8,
                                               "max_consecutive_target_errors": 2}),
                      concurrency=2)
        assert len(srv.requests) == 2
    assert r.stop_reason == "target_errors"


# ---------------- no gate: unchanged ----------------

@pytest.mark.asyncio
async def test_dataset_without_preflight_runs_all_in_order_and_has_no_gate_fields():
    tests = [case("a1", "a"), case("a2", "a"), case("b1", "b")]
    with FakeChatServer(reply) as srv:
        r = await run(make_ds(srv.url, tests))
        assert called(srv) == ["a1", "a2", "b1"]
    assert r.preflight is None and not r.stopped_early
    import json
    assert not (set(json.loads(r.to_json())) & {
        "stopped_early", "stop_reason", "skipped_categories", "not_run",
        "not_run_by_category", "preflight"})


# ---------------- stored results / resume ----------------

@pytest.mark.asyncio
async def test_stopped_run_stores_only_ran_cases_and_missing_picks_up_the_rest(tmp_path):
    from core.missing import select_missing
    tests = [case("a1", "a"), case("a2", "a"), case("a3", "a")]
    tests[0]["input"] += f" {BAD}"
    store = SqliteStorage(f"sqlite:///{tmp_path}/s.db")
    with FakeChatServer(reply) as srv:
        ds = make_ds(srv.url, tests, {"per_category": 1})
        r = await run(ds, storage=store)
    assert r.stop_reason == "preflight_ratio"
    assert ids(select_missing(ds, store).selected) == ["a2", "a3"]
    store.save_run(r)
    back = store.get_run(r.run_id)
    assert back.stopped_early and back.stop_reason == "preflight_ratio"
    assert back.not_run == 2 and back.not_run_by_category == {"a": 2}
    assert back.preflight.per_category["a"].total == 1


# ---------------- config ----------------

@pytest.mark.parametrize("bad", [
    {"min_pass_ratio": 1.5}, {"min_pass_ratio": -0.1}, {"per_category": 0},
    {"on_category_zero": "abort"}, {"max_consecutive_target_errors": 0},
    {"per_category": True}, {"unknown": 1},
])
def test_bad_values_are_configuration_errors(bad):
    with pytest.raises(ValidationError):
        PreflightConfig(**bad)


def test_defaults():
    c = PreflightConfig()
    assert (c.per_category, c.min_pass_ratio, c.on_category_zero,
            c.max_consecutive_target_errors) == (2, 0.5, "skip", 3)


def test_directory_dataset_manifest_and_yaml_load_the_block(tmp_path):
    d = tmp_path / "bench"
    d.mkdir()
    (d / "dataset.yaml").write_text(
        "name: b\ntarget: http://x\npreflight:\n  per_category: 1\n  min_pass_ratio: 0.8\n")
    (d / "c.jsonl").write_text('{"id": "x", "input": "q"}\n')
    assert load_dataset(d).preflight.min_pass_ratio == 0.8
    y = tmp_path / "s.yaml"
    y.write_text("name: s\ntarget: http://x\npreflight: {}\ntests:\n  - {id: x, input: q}\n")
    assert load_dataset(y).preflight == PreflightConfig()


def test_bad_block_fails_the_dataset_load(tmp_path):
    y = tmp_path / "s.yaml"
    y.write_text("name: s\ntarget: http://x\npreflight: {min_pass_ratio: 2}\ntests: []\n")
    with pytest.raises(ValueError):
        load_dataset(y)


def test_conversation_dataset_rejects_preflight():
    with pytest.raises(ValueError, match="conversation"):
        ConversationDataset(name="c", target="http://x", tests=[],
                            preflight=PreflightConfig())
